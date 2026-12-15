"""TierHopper's cloud service as one always-on process: the HTTPS endpoints plus the scheduler.

Hosted on Railway (`tierhopper control deploy`). What runs, all times in UTC:

    scheduler pass     every 5 minutes: polls running jobs, moves them when needed, starts waiting ones
    morning check      every day 11:00 (08:00 São Paulo): is each connected provider still answering
    weekly discovery   Monday 11:00 (08:00 São Paulo): search for new free GPU tiers (needs a Claude API key)
    weekly summary     Monday 12:00 (09:00 São Paulo): usage summary on WhatsApp

Every task runs on one thread, one after the other, so two scheduler passes never overlap. A task that was due
while the service was down or restarting is not run late: the next one runs at its own time.

All credentials come from the service's own variables, as TIERHOPPER_* (see `tierhopper control deploy`).
"""

from __future__ import annotations

import os
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from tierhopper.control_plane.web import build_api, service

TICK_EVERY = timedelta(minutes=1)  # free GPUs get 3 minutes to start: look often


def last_slot(now: datetime, hour: int, weekday: int | None = None) -> datetime:
    """The latest moment, not after `now`, of a task that runs at `hour`:00 UTC every day, or only on
    `weekday` (Monday is 0)."""
    slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=1)
    if weekday is not None:
        slot -= timedelta(days=(slot.weekday() - weekday) % 7)
    return slot


@dataclass
class Task:
    name: str
    run: Callable[[], object]
    every: timedelta | None = None  # a fixed interval...
    hour: int | None = None  # ...or a time of day (UTC),
    weekday: int | None = None  # on one day of the week only
    last: datetime = field(default_factory=lambda: datetime.now(UTC))

    def due(self, now: datetime) -> bool:
        if self.every is not None:
            return now - self.last >= self.every
        return last_slot(now, self.hour or 0, self.weekday) > self.last


def tick() -> dict:
    return service().tick()


def morning_check() -> str:
    rows = service().check_providers()
    return ", ".join(f"{r['provider']}={'ok' if r['ok'] else 'DOWN'}" for r in rows)


def weekly_summary() -> str:
    from tierhopper import notify

    if not notify.configured():
        return "skipped: WhatsApp is not set up"
    notify.WhatsApp().weekly(service().usage_report("week"))
    return "sent"


def weekly_discovery() -> str:
    from tierhopper import command, discovery

    if not command.configured():
        return "skipped: no Claude API key"
    th = service()
    result = discovery.run_discovery(th.store, notifier=th.notifier)
    return f"{result['reported']} reported, added {result['added_to_registry']}"


def tasks(started: datetime) -> list[Task]:
    return [
        Task("tick", tick, every=TICK_EVERY, last=started - TICK_EVERY),  # the first pass runs at once
        Task("morning check", morning_check, hour=11, last=started),
        Task("weekly discovery", weekly_discovery, hour=11, weekday=0, last=started),
        Task("weekly summary", weekly_summary, hour=12, weekday=0, last=started),
    ]


class Scheduler:
    def __init__(self, todo: list[Task], clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.todo, self.clock = todo, clock
        self.state: dict[str, dict] = {}
        self._wake = threading.Event()

    def wake(self) -> None:
        """A job was handed over or changed: make the scheduler pass now, not at its next turn."""
        for task in self.todo:
            if task.name == "tick":
                task.last = datetime.min.replace(tzinfo=UTC)
        self._wake.set()

    def run_due(self) -> list[str]:
        ran = []
        for task in self.todo:
            now = self.clock()
            if not task.due(now):
                continue
            task.last = now
            try:
                result, ok = task.run(), True
            except Exception as e:  # noqa: BLE001 - one failed task must never stop the scheduler
                traceback.print_exc()
                result, ok = f"{type(e).__name__}: {e}"[:300], False
            self.state[task.name] = {"at": now.isoformat(timespec="seconds"), "ok": ok}
            print(f"{task.name}: {result}", flush=True)
            ran.append(task.name)
        return ran

    def forever(self, pause_s: float = 20) -> None:
        while True:
            self.run_due()
            self._wake.wait(pause_s)
            self._wake.clear()

    def health(self) -> dict:
        return {"scheduler": self.state}


def main() -> None:
    import uvicorn

    scheduler = Scheduler(tasks(datetime.now(UTC)))
    threading.Thread(target=scheduler.forever, name="scheduler", daemon=True).start()
    uvicorn.run(build_api(health=scheduler.health, wake=scheduler.wake), host="0.0.0.0",
                port=int(os.environ.get("PORT", "8080")), log_level="warning")


if __name__ == "__main__":
    main()

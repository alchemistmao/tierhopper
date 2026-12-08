"""The cloud service: when its tasks run, what its endpoints accept, and how the deploy reads Railway."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from tierhopper.control_plane import railway
from tierhopper.control_plane.server import Scheduler, Task, last_slot, tasks
from tierhopper.control_plane.web import build_api


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)  # 7 December 2026 is a Monday


def test_last_slot_of_a_daily_and_of_a_weekly_task():
    assert last_slot(at(9, 10, 59), hour=11) == at(8, 11)
    assert last_slot(at(9, 11, 0), hour=11) == at(9, 11)
    assert last_slot(at(9, 11, 0), hour=11, weekday=0) == at(7, 11)  # Wednesday: last Monday
    assert last_slot(at(7, 10, 59), hour=11, weekday=0) == datetime(2026, 11, 30, 11, tzinfo=UTC)
    assert last_slot(at(7, 12, 0), hour=12, weekday=0) == at(7, 12)


def test_a_timed_task_runs_once_at_its_time_and_never_late_after_a_restart():
    task = Task("check", lambda: None, hour=11, last=at(8, 10, 30))
    assert not task.due(at(8, 10, 59))
    assert task.due(at(8, 11, 0))
    task.last = at(8, 11, 0)
    assert not task.due(at(8, 23, 0))
    assert task.due(at(9, 11, 1))
    restarted = Task("check", lambda: None, hour=11, last=at(8, 11, 30))  # came up after today's time
    assert not restarted.due(at(8, 12, 0))


def test_the_scheduler_passes_at_once_then_every_five_minutes_and_survives_a_failing_task():
    clock = [at(8, 10, 0)]
    ran = []

    def boom():
        raise RuntimeError("provider down")

    todo = [Task("tick", lambda: ran.append("tick"), every=timedelta(minutes=5), last=clock[0] - timedelta(minutes=5)),
            Task("morning check", boom, hour=11, last=clock[0])]
    scheduler = Scheduler(todo, clock=lambda: clock[0])
    assert scheduler.run_due() == ["tick"]
    clock[0] = at(8, 10, 4)
    assert scheduler.run_due() == []
    clock[0] = at(8, 11, 0)
    assert scheduler.run_due() == ["tick", "morning check"]
    assert scheduler.health()["scheduler"]["morning check"]["ok"] is False
    clock[0] = at(8, 11, 5)
    assert scheduler.run_due() == ["tick"] and ran == ["tick"] * 3


def test_the_real_task_list_keeps_the_times_it_had():
    by_name = {t.name: t for t in tasks(at(8, 10, 0))}
    assert by_name["tick"].every == timedelta(minutes=5) and by_name["tick"].due(at(8, 10, 0))
    assert (by_name["morning check"].hour, by_name["morning check"].weekday) == (11, None)
    assert (by_name["weekly discovery"].hour, by_name["weekly discovery"].weekday) == (11, 0)
    assert (by_name["weekly summary"].hour, by_name["weekly summary"].weekday) == (12, 0)


class FakeService:
    def __init__(self):
        self.calls = []

    def handle_heartbeat(self, body, token):
        self.calls.append(("heartbeat", body, token))
        return {"ok": True}

    def handle_action(self, token, method):
        self.calls.append(("action", token, method))
        return 200, "<p>done</p>"

    def dashboard_action(self, job_id, action, args):
        self.calls.append(("dashboard", job_id, action, args))
        return {"job_id": job_id, "status": "cancelled"}


def client(monkeypatch):
    from tierhopper import credentials

    monkeypatch.setattr(credentials, "get_secret", lambda p, f: "dash-secret" if f == "dashboard_secret" else None)
    fake = FakeService()
    return TestClient(build_api(lambda: fake, health=lambda: {"scheduler": {"tick": {"ok": True}}})), fake


def test_endpoints_pass_requests_to_the_service(monkeypatch):
    web, fake = client(monkeypatch)
    assert web.get("/health").json() == {"ok": True, "scheduler": {"tick": {"ok": True}}}
    sent = web.post("/ingest", json={"attempt_id": "a1", "kind": "progress"}, headers={"Authorization": "Bearer tok"})
    assert sent.json() == {"ok": True}
    assert fake.calls[-1] == ("heartbeat", {"attempt_id": "a1", "kind": "progress"}, "tok")
    assert web.get("/action", params={"t": "abc"}).text == "<p>done</p>"
    assert web.post("/action", data={"t": "abc"}).status_code == 200
    assert fake.calls[-1] == ("action", "abc", "POST")


def test_dashboard_buttons_need_the_dashboard_secret(monkeypatch):
    web, fake = client(monkeypatch)
    assert web.post("/api/jobs/j1/cancel", json={}).status_code == 401
    assert web.post("/api/jobs/j1/cancel", json={}, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert web.post("/api/command", json={"text": "hi"}).status_code == 401
    assert not fake.calls
    ok = web.post("/api/jobs/j1/cancel", headers={"Authorization": "Bearer dash-secret"})  # no body at all
    assert ok.json() == {"job_id": "j1", "status": "cancelled"}
    assert fake.calls[-1] == ("dashboard", "j1", "cancel", {})


def test_domains_are_found_in_any_shape_railway_answers():
    assert railway._domains({"domains": {"serviceDomains": [{"domain": "control-x.up.railway.app"}],
                                         "customDomains": []}}) == ["control-x.up.railway.app"]
    assert railway._domains([{"domain": "a.up.railway.app", "port": 8080}]) == ["a.up.railway.app"]
    assert railway._domains(None) == []


def test_secret_values_go_to_railway_on_standard_input_not_on_the_command_line(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(railway, "run", lambda *args, cwd, stdin=None, timeout=900: seen.append((args, stdin)) or "")
    railway.set_variables({"TIERHOPPER_R2_SECRET_ACCESS_KEY": "very-secret"}, "control", tmp_path)
    args, stdin = seen[0]
    assert stdin == "very-secret" and "very-secret" not in " ".join(args)
    assert args == ("variable", "set", "TIERHOPPER_R2_SECRET_ACCESS_KEY", "--stdin", "--service", "control",
                    "--skip-deploys")

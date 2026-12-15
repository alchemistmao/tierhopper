"""Application service: the operations behind the MCP tools, the CLI and the control plane."""

from __future__ import annotations

import contextlib
import dataclasses
import glob
import json
import os
import re
import shutil
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from tierhopper import config, credentials, ingest
from tierhopper.adapters import DOCKER_READY, IMPLEMENTED, AdapterError, ProviderAdapter, get_adapter
from tierhopper.adapters.base import AttemptPlan, AttemptState, build_package, extract_tar, reports_progress
from tierhopper.models import (
    Attempt,
    AttemptStatus,
    CreditSnapshot,
    CreditSource,
    CreditUnit,
    EndReason,
    Event,
    GpuOffer,
    Job,
    JobStatus,
    Provider,
    ProviderKind,
    ProviderStatus,
    Shard,
    now,
)
from tierhopper.progress import parse_counter, parse_report, parse_step
from tierhopper.redact import redact
from tierhopper.registry import sync_registry
from tierhopper.routing import COST_MARGIN, Candidate, plan_route, speed_of
from tierhopper.spec import DOCKER_UNSUPPORTED, PROGRESS_MISSING, PROGRESS_NOT_CALLED, JobSpec, SpecError, load_spec
from tierhopper.stats import ProviderStats, compute_stats, estimate_t4_hours
from tierhopper.storage_r2 import Keys
from tierhopper.store.base import NotFound, Store

# Without a CUDA compiler (most provider images), vLLM must not pick samplers that build kernels at
# run time (FlashInfer needs nvcc). Only read by vLLM; every other job ignores it.
NO_COMPILER_ENV = {"VLLM_USE_FLASHINFER_SAMPLER": "0"}


# Plain words for why a free provider dropped a job (shown when asking to pay).
WHY = {EndReason.ERROR: "the job hit an error there", EndReason.CREDIT_EXHAUSTED: "its free credit ran out",
       EndReason.PREEMPTED: "the machine was taken back", EndReason.SESSION_LIMIT: "its time limit was reached",
       EndReason.CANCELLED: "it was stopped"}
NO_GPU_PREFIX = "no GPU from "  # how the message of a run withdrawn from a provider's queue starts
NO_GPU_IN_TIME = "gave it no machine in time"


def error_line(log: str) -> str:
    """The line of a failed program's output that says what went wrong. A Python program that starts another
    one ends with a `CalledProcessError` naming only the command: the cause is the error printed before it."""
    lines = [ln.strip() for ln in log.splitlines() if ln.strip() and not ln.strip().startswith("job ended:")]
    raised = [ln for ln in lines if re.match(r"[\w.]+(Error|Exception|Exit|Interrupt)\b.*:", ln)]
    cause = [ln for ln in raised if "CalledProcessError" not in ln]
    return (cause or raised or lines or [""])[-1]


def place() -> str:
    """Where this process starts jobs from. Each place has its own copy of the provider logins."""
    return "cloud" if os.environ.get("TIERHOPPER_PLACE") == "cloud" else "this computer"


def paid_reason(failures: dict[str, str], provider: str, cost: float) -> str:
    """Why we ask to pay, in the user's terms: what happened on each free provider, then the price."""
    why = "; ".join(f"{name}: {text}" for name, text in failures.items()) or "no free GPU is available now"
    price = "less than $0.01" if cost < 0.01 else f"about ${cost:.2f}"
    return f"No free GPU could run this job ({why}). Continue on {provider} for {price}?"


class SetupNeeded(RuntimeError):
    """The installation is not ready to run jobs; the message says what the user has to do."""


NO_PROVIDER = ("No GPU provider is connected yet. Run `tierhopper setup` in a terminal "
               "(about 5 minutes, free), then submit again.")
SMOKE_SPEC = Path(__file__).resolve().parent / "smoke"
MODAL_OVERHEAD = 1.10  # CPU/memory billed on top of GPU time
SESSION_MARGIN = timedelta(minutes=15)  # stop before a provider's session limit to save a checkpoint
MAX_HOPS = 10
PACKAGE_KEEP = timedelta(days=7)   # a finished job's code package is removed from storage after this
CLAIM_TTL = timedelta(minutes=20)  # a provider may take minutes to build an image before the job is submitted
MAX_ERRORS = 2
PAID_OPTIONS = 3  # the cheapest paid choices shown to the owner when asking to pay
# How long an approved paid machine may stay unavailable before the owner is asked again, with today's prices.
CHOICE_TTL = timedelta(minutes=10)
PRICE_TTL = timedelta(minutes=1)  # a marketplace price read is reused this long
APPROVAL_GPU_HOURS = 12.0  # ask before a job estimated above this many GPU-hours (env override)
SECRET_MISSING = ("this job needs the secret{s} {names}, not saved on this computer. Save {it} once (the value "
                  "is typed hidden, never shown or logged):\n{commands}")
CREDIT_WORDS = ("quota", "credit", "billing", "payment method", "insufficient funds", "spend limit")

# How an attempt ended -> (end reason, counts as a failure, exclude this provider for the shard)
HOP_RULES = {
    EndReason.SESSION_LIMIT: (False, False),
    EndReason.PREEMPTED: (False, False),
    EndReason.CREDIT_EXHAUSTED: (False, True),
    EndReason.ERROR: (True, True),
}


def match_gpu(name: str, vram_total_mb: Any, catalog: list) -> str | None:
    """Catalog type for what nvidia-smi reports (e.g. "NVIDIA A100-SXM4-40GB" -> "A100-40GB")."""
    text = name.upper().replace(" ", "")
    if not text:
        return None
    gb = float(vram_total_mb) / 1024 if isinstance(vram_total_mb, int | float) else None
    best = None
    for offer in sorted(catalog, key=lambda g: -len(g.type)):
        family = offer.type.upper().split("-")[0]
        if family in text and (gb is None or abs(offer.vram_gb - gb) <= offer.vram_gb * 0.15):
            best = offer.type
            break
    return best


def shard_items(spec: JobSpec, root: Path) -> list[list[str]]:
    """Split the work: `shard.over` (glob, relative to the job root) or `shard.count` parts."""
    if spec.shard is None:
        return [[]]
    if spec.shard.count:
        return [[] for _ in range(spec.shard.count)]
    files = sorted(os.path.relpath(p, root) for p in glob.glob(str(root / spec.shard.over), recursive=True)
                   if os.path.isfile(p))
    if not files:
        raise ValueError(f"shard.over matched no files: {spec.shard.over}")
    parts = min(len(files), max(spec.shard.max_parallel * 2, 1))
    return [files[i::parts] for i in range(parts)]


class Blobs(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes | None: ...
    def exists(self, key: str) -> bool: ...
    def presign_get(self, key: str, ttl: timedelta) -> str: ...
    def presign_put(self, key: str, ttl: timedelta) -> str: ...


def default_blobs() -> Blobs | None:
    from tierhopper import storage_r2

    return storage_r2.R2() if storage_r2.configured() else None



def secret_missing(names: list[str]) -> str:
    return SECRET_MISSING.format(s="s" if len(names) > 1 else "", names=", ".join(names),
                                 it="them" if len(names) > 1 else "it",
                                 commands="\n".join(f"  tierhopper secret set {n}" for n in names))


def waiting_why(rejected: list, providers: list[Provider]) -> str | None:
    """Why no free provider takes a waiting job, in one line: each connected free provider and its reason."""
    names = {p.id: p.name for p in providers if p.status == ProviderStatus.ACTIVE and p.kind != ProviderKind.PAID}
    parts = [f"{names[r.provider_id]}: {r.reason}" for r in rejected if r.provider_id in names]
    return "; ".join(parts) or None

class TierHopper:
    def __init__(self, store: Store, adapter_factory: Callable[[str], ProviderAdapter] = get_adapter,
                 results_dir: Path | None = None, blobs: Blobs | None | str = "auto",
                 packages_dir: Path | None = None, sync: bool = True, notifier: Any = None,
                 handoff: bool | None = None) -> None:
        results_dir = results_dir or config.results_dir()
        packages_dir = packages_dir or config.packages_dir()
        self.store = store
        self.notifier = notifier
        self._stats: tuple[float, dict[str, ProviderStats]] | None = None
        self.adapter_factory = adapter_factory
        self.results_dir = results_dir
        self.packages_dir = packages_dir
        self.blobs: Blobs | None = default_blobs() if blobs == "auto" else blobs  # type: ignore[assignment]
        self._adapters: dict[str, ProviderAdapter] = {}
        self._prices: dict[tuple, tuple[datetime, float | None]] = {}
        if sync:
            sync_registry(store)
        # Hand-off: where a cloud service runs, it alone decides where jobs run, when they move and when to ask
        # to pay. Every other process (the MCP of each session, the CLI) only hands jobs over and reads state,
        # so a process started days ago, with old code or old data, can never decide anything.
        self.handoff = handoff if handoff is not None else (
            place() != "cloud" and type(store).__name__ == "SupabaseStore"
            and bool(credentials.get_secret("control", "ingest_url")))

    def adapter(self, provider: Provider) -> ProviderAdapter:
        if provider.adapter not in self._adapters:
            self._adapters[provider.adapter] = self.adapter_factory(provider.adapter)
        return self._adapters[provider.adapter]

    # ---- credits -------------------------------------------------------------------------------
    def month_usage_usd(self, provider_id: str) -> float:
        start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return self.store.usage_since(provider_id, start)[1]

    def month_spent_usd(self, provider_id: str) -> float:
        start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return sum(a.cost_usd for a in self.store.list_attempts_since(start) if a.provider_id == provider_id)

    def refresh_credit(self, provider: Provider) -> CreditSnapshot:
        if provider.kind == ProviderKind.PAID:
            used = self.month_spent_usd(provider.id)
        elif provider.credit_model.type == "one_time_usd":  # never resets: count everything ever used
            used = self.store.usage_since(provider.id, datetime(2020, 1, 1, tzinfo=UTC))[1]
        else:
            used = self.month_usage_usd(provider.id) * (MODAL_OVERHEAD if provider.id == "modal" else 1)
        reading = self.adapter(provider).credit_remaining(provider, used_usd=used)
        remaining = reading.remaining
        if reading.source == CreditSource.ESTIMATE and provider.credit_model.type == "monthly_usd":
            # No official number from here (e.g. the cloud scheduler): start from the last official one and
            # take off what ran since, instead of adding up our own records for the whole month.
            anchored = self._since_official(provider)
            remaining = anchored if anchored is not None else remaining
        snap = CreditSnapshot(provider_id=provider.id, remaining=remaining, unit=reading.unit,
                              source=reading.source, expires_at=reading.resets_at)
        return self.store.add_credit_snapshot(snap)

    def _since_official(self, provider: Provider) -> float | None:
        official = self.store.latest_credit(provider.id, source=CreditSource.API.value)
        month = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if official is None or official.measured_at < month:
            return None
        spent = 0.0
        prices = {g.type: g.usd_per_hour for g in provider.gpu_catalog}
        for a in self.store.list_attempts_since(month):
            if a.provider_id != provider.id or (a.ended_at and a.ended_at <= official.measured_at):
                continue
            ran = ((a.ended_at or now()) - max(a.started_at, official.measured_at)).total_seconds() / 3600
            spent += max(ran, 0.0) * prices.get(a.gpu_type, 0.0)
        return official.remaining - spent * COST_MARGIN

    def _committed(self) -> dict[str, float]:
        """What the jobs running now are still expected to use on each provider (dollars, or GPU hours on
        hour-based credit). Two jobs must not both count on the same free dollars."""
        providers = {p.id: p for p in self.store.list_providers()}
        out: dict[str, float] = {}
        for a in self.store.list_active_attempts():
            p = providers.get(a.provider_id)
            if p is None or p.kind == ProviderKind.PAID:
                continue
            try:
                shard = self.store.get_shard(a.shard_id)
                job = self.store.get_job(shard.job_id)
                gpu = next((g for g in p.gpu_catalog if g.type == a.gpu_type), None)
                speed = speed_of(gpu, self.stats().get(p.id)) if gpu else 1.0
                t4 = job.estimate.get("t4_hours")
                hours = (t4 * (1 - shard.progress) / speed) if t4 else self._spec(job).timeout_minutes / 60
            except Exception:  # noqa: BLE001 - never block routing on one odd record
                continue
            hourly = p.credit_model.type == "weekly_hours"
            out[p.id] = out.get(p.id, 0.0) + (hours if hourly else hours * (gpu.usd_per_hour if gpu else 0)
                                              * COST_MARGIN)
        return out

    def refresh_stale_credits(self, max_age: timedelta = timedelta(minutes=10)) -> int:
        """Keep the credit numbers current while jobs run (the dashboard reads the latest snapshot)."""
        refreshed = 0
        for p in self.store.list_providers():
            if p.status != ProviderStatus.ACTIVE or p.adapter not in IMPLEMENTED:
                continue
            last = self.store.latest_credit(p.id)
            if last is not None and now() - last.measured_at < max_age:
                continue
            with contextlib.suppress(Exception):  # a provider API hiccup must not stop the scheduler
                self.refresh_credit(p)
                refreshed += 1
        return refreshed

    def check_providers(self, only: list[str] | None = None, retry_after_s: float = 30) -> list[dict[str, Any]]:
        """Health check (every morning, and right after a provider refuses a job): ask each connected
        provider whether our login still works. No GPU is started, so it costs nothing. A provider that
        fails twice is marked unavailable and skipped by routing; it comes back as soon as it passes."""
        import time
        from concurrent.futures import ThreadPoolExecutor

        providers = [p for p in self.store.list_providers()
                     if p.status in (ProviderStatus.ACTIVE, ProviderStatus.UNAVAILABLE)
                     and p.adapter in IMPLEMENTED and (only is None or p.id in only)]

        def probe(p: Provider) -> tuple[bool, str]:
            try:
                result = self.adapter(p).validate_credentials()
                return result.ok, result.detail
            except Exception as e:  # noqa: BLE001
                return False, redact(f"{type(e).__name__}: {e}")

        def check(p: Provider) -> tuple[bool, str]:
            ok, detail = probe(p)
            if not ok and retry_after_s:  # one more try: a blip is not an outage
                time.sleep(retry_after_s)
                ok, detail = probe(p)
            return ok, detail

        with ThreadPoolExecutor(max_workers=max(len(providers), 1)) as pool:
            outcomes = list(pool.map(check, providers))
        rows, down, back = [], [], []
        here = place()
        for p, (ok, detail) in zip(providers, outcomes, strict=True):
            was = p.status
            with contextlib.suppress(NotFound):
                p = self.store.get_provider(p.id)  # keep what the other place wrote while we were checking
            health = {**p.health, here: {"ok": ok, "detail": redact(detail)[:300], "at": now().isoformat()}}
            # Active means it works everywhere jobs are started from: this computer and the cloud scheduler.
            broken = sorted(where for where, h in health.items() if not h.get("ok"))
            new = ProviderStatus.UNAVAILABLE if broken else ProviderStatus.ACTIVE
            self.store.upsert_provider(p.model_copy(update={"status": new, "health": health,
                                                            "updated_at": now()}))
            row = {"provider": p.id, "name": p.name, "ok": ok, "detail": redact(detail)[:300],
                   "changed": new != was, "checked_from": here, "not_working_on": broken}
            if not ok:
                row["fix"] = f"tierhopper connect {p.id}"
                if new != was:
                    down.append(row)
            elif new != was:
                back.append(p.name)
            rows.append(row)
        if (down or back) and self.notifier:
            with contextlib.suppress(Exception):
                self.notifier.providers_health(down, back)
        return rows

    def check_if_stale(self, max_age: timedelta = timedelta(minutes=30)) -> None:
        """A provider shown as active must be working: re-check from this place any login not checked lately."""
        here, stale = place(), []
        for p in self.store.list_providers():
            if p.status not in (ProviderStatus.ACTIVE, ProviderStatus.UNAVAILABLE) or p.adapter not in IMPLEMENTED:
                continue
            at = (p.health.get(here) or {}).get("at")
            if not at or now() - datetime.fromisoformat(at) > max_age:
                stale.append(p.id)
        if stale:
            with contextlib.suppress(Exception):
                self.check_providers(stale, retry_after_s=3)

    def credits_status(self, refresh: bool = True) -> list[dict[str, Any]]:
        rows = []
        for p in self.store.list_providers():
            row: dict[str, Any] = {"provider": p.id, "name": p.name, "kind": p.kind.value,
                                   "status": p.status.value}
            if p.status == ProviderStatus.ACTIVE and p.adapter in IMPLEMENTED:
                try:
                    snap = self.refresh_credit(p) if refresh else self.store.latest_credit(p.id)
                except Exception as e:  # noqa: BLE001 - report, never crash the status call
                    row["error"] = redact(str(e))[:300]
                    snap = self.store.latest_credit(p.id)
                if snap:
                    row.update(remaining=round(snap.remaining, 2), unit=snap.unit.value,
                               source=snap.source.value, total=p.credit_model.amount,
                               resets_at=snap.expires_at.isoformat() if snap.expires_at else None)
            else:
                row["how_to_connect"] = f"tierhopper connect {p.id}"
            if p.spend_cap_usd:
                row["spend_cap_usd"] = p.spend_cap_usd
                row["spent_this_month_usd"] = round(self.month_spent_usd(p.id), 2)
            rows.append(row)
        return rows

    def _routing_credits(self, providers: list[Provider], refresh: bool) -> dict[str, CreditSnapshot | None]:
        credits: dict[str, CreditSnapshot | None] = {}
        for p in providers:
            if p.status != ProviderStatus.ACTIVE or p.adapter not in IMPLEMENTED:
                credits[p.id] = None
                continue
            try:
                credits[p.id] = self.refresh_credit(p) if refresh else self.store.latest_credit(p.id)
            except Exception:  # noqa: BLE001 - fall back to the last known value
                credits[p.id] = self.store.latest_credit(p.id)
        return credits

    # ---- submit --------------------------------------------------------------------------------
    def submit_job(self, spec_path: str, dry_run: bool = False) -> dict[str, Any]:
        spec, root = load_spec(spec_path)
        self.check_if_stale()
        limit, taker = self._package_limit()
        try:
            package = build_package(root, limit=limit)  # too big is told before anything starts
        except AdapterError as e:
            if "job package is" not in str(e):
                raise
            raise AdapterError(
                f"{e.args[0].split(';')[0]}. No connected provider can take a job folder that big: the largest "
                f"accepted is {limit / 2**20:g} MB ({taker or 'no provider connected'}"
                f"{'' if self.blobs is not None else '; storage is not configured, which keeps the limit low'}). "
                "Keep only code in the folder and let the script download data and models, or list what to "
                "leave out in a .tierhopperignore file.") from None
        # Progress is part of the job's contract, checked before anything starts: either the job reports it,
        # or it says plainly that it does not. Nobody should have to guess how far a running job is.
        if spec.progress is None:
            raise SpecError(PROGRESS_MISSING)
        if spec.progress != "none" and not reports_progress(package):
            raise SpecError(PROGRESS_NOT_CALLED % spec.progress.unit)
        if spec.docker and not DOCKER_READY:
            raise SpecError(DOCKER_UNSUPPORTED)
        _, missing = credentials.job_secrets(spec.secrets)
        if missing:
            raise SpecError(secret_missing(missing))
        providers = self.store.list_providers()
        stats = self.stats()
        t4_hours, source = self._t4_hours(spec, stats)
        if self.handoff and not dry_run:
            if not any(p.status == ProviderStatus.ACTIVE for p in providers):
                raise SetupNeeded(NO_PROVIDER)
            job = self._create_job(spec, root, package, {"t4_hours": t4_hours, "source": source,
                                                         "handed_over": True}, [])
            self.wake_cloud()
            return {"job_id": job.id, "status": job.status.value, "needs_approval": None,
                    "approve_command": None, "providers": [], "plan": [], "not_used": {},
                    "estimate": job.estimate, "shards": len(self.store.list_shards(job.id)),
                    "checkpoints": self.blobs is not None}
        candidates, rejected = plan_route(spec, providers, self._routing_credits(providers, refresh=True),
                                          stats=stats, busy=self._busy(), t4_hours=t4_hours,
                                          committed=self._committed(),
                                          package_bytes=len(package), storage=self.blobs is not None)
        plan = [{"provider": c.provider.id, "gpu": c.gpu.type, "score": c.score} for c in candidates]
        why_not = {r.provider_id: r.reason for r in rejected}
        items = shard_items(spec, root)
        estimate = self._estimate(candidates[0] if candidates else None, stats, t4_hours, source)
        reason = self._approval_reason(estimate)
        base = {"plan": plan, "not_used": why_not, "estimate": estimate, "shards": len(items),
                "checkpoints": self.blobs is not None}
        if not any(p.status == ProviderStatus.ACTIVE for p in providers):
            if dry_run:
                return {"dry_run": True, "needs_approval": reason, **base, "next_step": NO_PROVIDER}
            raise SetupNeeded(NO_PROVIDER)
        if dry_run:
            return {"dry_run": True, "needs_approval": reason, **base}

        job = self._create_job(spec, root, package, estimate, plan, items)
        self._begin(job, spec, providers, candidates, reason)
        job = self.store.get_job(job.id)
        reason = (job.estimate.get("approval") or {}).get("reason") if job.status == JobStatus.AWAITING_APPROVAL \
            else None
        running = [a for s in self.store.list_shards(job.id) for a in self.store.list_attempts(s.id)
                   if a.external_ref]  # machines really started, not withdrawn claims
        return {"job_id": job.id, "status": job.status.value, "needs_approval": reason,
                "approve_command": f"tierhopper approve {job.id}" if reason else None,
                "providers": sorted({a.provider_id for a in running}), **base}

    def _create_job(self, spec: JobSpec, root: Path, package: bytes, estimate: dict, plan: list,
                    items: list | None = None) -> Job:
        items = items if items is not None else shard_items(spec, root)
        project = self.store.get_or_create_project(spec.project)
        job = Job(project_id=project.id, name=spec.name,
                  spec=spec.model_dump() | {"_root": str(root), "_package_bytes": len(package)},
                  spec_hash=spec.spec_hash(), estimate=estimate)
        self._save_package(job, package)
        self.store.create_job(job)
        for idx, chunk in enumerate(items):
            self.store.create_shard(Shard(job_id=job.id, idx=idx, total=len(items), items=chunk))
        self._event(job, "submitted", plan=plan, shards=len(items))
        return job

    def _start_handed_over(self, job: Job) -> None:
        """The cloud service takes a job another process handed over: the same first decision submit makes."""
        fresh = self.store.get_job(job.id)
        if not fresh.estimate.pop("handed_over", None) or fresh.status != JobStatus.QUEUED:
            return
        self.store.update_job(fresh)
        spec, providers, stats = self._spec(fresh), self.store.list_providers(), self.stats()
        t4_hours, source = self._t4_hours(spec, stats)
        candidates, _ = plan_route(spec, providers, self._routing_credits(providers, refresh=True),
                                   stats=stats, busy=self._busy(), t4_hours=t4_hours,
                                   committed=self._committed(), package_bytes=fresh.spec.get("_package_bytes"),
                                   storage=self.blobs is not None)
        fresh.estimate.update(self._estimate(candidates[0] if candidates else None, stats, t4_hours, source))
        self.store.update_job(fresh)
        self._begin(fresh, spec, providers, candidates, self._approval_reason(fresh.estimate))

    def _begin(self, job: Job, spec: JobSpec, providers: list[Provider], candidates: list, reason: str | None
               ) -> None:
        if reason and not candidates:
            # Too big for the automatic limit AND nothing free can run it: one question (pay, or wait for
            # free credit), not a size question followed by a payment question.
            first = self.store.list_shards(job.id)[0]
            if self._ask_for_paid(job, first, spec, providers, self._routing_credits(providers, refresh=False),
                                  set()):
                reason = self.store.get_job(job.id).estimate["approval"]["reason"]
            else:
                self._request_approval(job, reason)
        elif reason:
            self._request_approval(job, reason)
        else:
            self._fill_parallel(job)

    def wake_cloud(self) -> None:
        """Tell the cloud service there is something to decide now, instead of at its next pass."""
        base = (credentials.get_secret("control", "ingest_url") or "").removesuffix("/ingest")
        key = credentials.get_secret("control", "dashboard_secret")
        if not base or not key:
            return
        import urllib.request

        req = urllib.request.Request(f"{base}/api/dispatch", data=b"{}", method="POST",
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        with contextlib.suppress(Exception):  # the next pass (one minute at most) does it anyway
            urllib.request.urlopen(req, timeout=5).close()  # noqa: S310 - our own https service

    def _t4_hours(self, spec: JobSpec, stats: dict) -> tuple[float | None, str]:
        """The job's size in T4-equivalent GPU-hours: measured from earlier runs of the same job, else exactly
        what its caller declared. Nothing is added on top: a size that is not measured is not invented."""
        hours = estimate_t4_hours(self.store, spec.spec_hash(), stats)
        if hours is not None:
            return hours, "history"  # the same job ran before: its real size
        if not spec.estimate_hours:
            return None, "unknown"
        return round(spec.estimate_hours, 3), "spec"

    @staticmethod
    def _estimate(best: Candidate | None, stats: dict, t4_hours: float | None, source: str) -> dict[str, Any]:
        if t4_hours is None or best is None:
            return {"gpu_hours": None, "market_usd": None, "source": "unknown", "t4_hours": t4_hours,
                    "gpu": best.gpu.type if best else None}
        speed = speed_of(best.gpu, stats.get(best.provider.id))
        hours = t4_hours / speed
        return {"gpu_hours": round(hours, 3), "market_usd": round(hours * best.gpu.usd_per_hour, 2),
                "source": source, "gpu": best.gpu.type, "t4_hours": round(t4_hours, 3),
                "speed_vs_t4": round(speed, 2)}

    @staticmethod
    def _approval_reason(estimate: dict[str, Any]) -> str | None:
        limit = float(os.environ.get("TIERHOPPER_APPROVAL_GPU_HOURS", APPROVAL_GPU_HOURS))
        hours = estimate.get("t4_hours")  # job size in T4-equivalent hours: independent of the GPU chosen
        if hours is not None and hours > limit:
            how = "measured from earlier runs" if estimate.get("source") == "history" else "declared by the job"
            return f"{hours:g} GPU-hours of work, {how} (above the automatic limit of {limit:g})"
        return None

    def _request_approval(self, job: Job, reason: str, paid: dict[str, Any] | None = None) -> None:
        job.status = JobStatus.AWAITING_APPROVAL
        job.estimate["approval"] = {"reason": reason, "requested_at": now().isoformat(), "paid": paid}
        self.store.update_job(job)
        self._event(job, "approval_requested", reason=reason, paid=paid)
        if self.notifier:
            self.notifier.approval_needed(job, reason, paid)

    def approve(self, job_id: str, allow_paid: bool = False, channel: str = "cli",
                option: int | None = None) -> dict[str, Any]:
        """Approve a job waiting for approval (over the GPU-hours limit and/or a paid provider).

        option: which of the paid choices shown to the owner (0 = the cheapest, the default)."""
        job = self.store.get_job(job_id)
        if job.status != JobStatus.AWAITING_APPROVAL:
            return {"job_id": job.id, "status": job.status.value, "note": "nothing to approve"}
        request = job.estimate.get("approval") or {}
        paid = request.get("paid") or None
        choices = (paid.get("options") or [paid]) if paid else []
        index = option or 0
        if choices and not 0 <= index < len(choices):
            return {"job_id": job.id, "status": job.status.value, "error": f"no paid choice number {index + 1}"}
        job.estimate["approval"] = {**request, "approved_at": now().isoformat(), "channel": channel,
                                    **({"chosen": index} if choices else {})}
        if choices:  # the run goes exactly where the owner chose, never to another paid machine
            job.spec["_paid_choice"] = {"provider": choices[index]["provider"], "gpu": choices[index]["gpu"],
                                        "usd_per_hour": choices[index].get("usd_per_hour")}
        if paid or allow_paid:
            job.spec["_allow_paid"] = True
        job.status = JobStatus.QUEUED
        self.store.update_job(job)
        self._event(job, "approved", channel=channel, paid=bool(job.spec.get("_allow_paid")))
        self._fill_parallel(job)
        job = self.store.get_job(job_id)
        return {"job_id": job.id, "status": job.status.value}

    def deny(self, job_id: str, channel: str = "cli") -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if job.status == JobStatus.AWAITING_APPROVAL:
            request = job.estimate.get("approval") or {}
            if request.get("paid"):  # "wait for free credit": back in line, free providers only
                job.status = JobStatus.QUEUED
                job.estimate["approval"] = {**request, "denied_at": now().isoformat()}
            else:
                job.status, job.finished_at = JobStatus.CANCELLED, now()
            self.store.update_job(job)
            self._event(job, "denied", channel=channel)
        return {"job_id": job.id, "status": job.status.value}

    def pause(self, job_id: str, channel: str = "cli", record: bool = True) -> dict[str, Any]:
        """channel says who asked: cli, mcp (the program that sent the job), dashboard or whatsapp."""
        job = self.store.get_job(job_id)
        if job.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
            return {"job_id": job.id, "status": job.status.value}
        for shard in self.store.list_shards(job.id):
            for a in self.store.list_attempts(shard.id):
                if not a.status.terminal:
                    self.adapter(self.store.get_provider(a.provider_id)).cancel(a.external_ref)
                    a.status, a.end_reason, a.ended_at = AttemptStatus.CANCELLED, EndReason.CANCELLED, now()
                    self.store.update_attempt(a)
            if shard.status == JobStatus.RUNNING:
                shard.status = JobStatus.QUEUED
                self.store.update_shard(shard)
        job.status = JobStatus.PAUSED
        self.store.update_job(job)
        if record:
            self._event(job, "paused", channel=channel)
        return {"job_id": job.id, "status": job.status.value}

    def cancel(self, job_id: str, channel: str = "cli") -> dict[str, Any]:
        """Stop a job for good: running attempts are stopped on the provider; saved progress is kept in R2."""
        job = self.store.get_job(job_id)
        if job.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
            return {"job_id": job.id, "status": job.status.value}
        self.pause(job_id, record=False)
        job = self.store.get_job(job_id)
        job.status, job.finished_at = JobStatus.CANCELLED, now()
        self.store.update_job(job)
        self._event(job, "cancelled", channel=channel)
        return {"job_id": job.id, "status": job.status.value}

    def resume(self, job_id: str, channel: str = "cli") -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if job.status == JobStatus.PAUSED:
            job.status = JobStatus.QUEUED
            self.store.update_job(job)
            self._event(job, "resumed", channel=channel)
            self._fill_parallel(job)
        return {"job_id": job.id, "status": self.store.get_job(job_id).status.value}

    # ---- packages ------------------------------------------------------------------------------
    def _save_package(self, job: Job, package: bytes) -> None:
        self.packages_dir.mkdir(parents=True, exist_ok=True)
        (self.packages_dir / f"{job.id}.tar.gz").write_bytes(package)
        if self.blobs:
            key = Keys(job.id).package
            self.blobs.put(key, package)
            job.spec["_package"] = key

    def _package_limit(self) -> tuple[int, str]:
        """Largest job folder any connected provider takes (bytes), and that provider's name. It comes from the
        providers' own limits: connecting one that takes more raises it, with no change here."""
        storage = self.blobs is not None
        known = [p for p in self.store.list_providers() if p.adapter in IMPLEMENTED]
        connected = [p for p in known if p.status in (ProviderStatus.ACTIVE, ProviderStatus.UNAVAILABLE)]
        best = max(connected or known, key=lambda p: p.limits.package_bytes(storage), default=None)
        return (best.limits.package_bytes(storage), best.name) if best else (0, "")

    def prune_packages(self, keep: timedelta = PACKAGE_KEEP) -> int:
        """Remove the stored code package of jobs that ended more than `keep` ago: packages can be large and
        the storage is free only up to a limit. Results and logs are kept. A later rerun packs the folder again."""
        removed = 0
        for job in self.store.list_jobs(limit=200):
            if job.status not in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED) or not job.finished_at \
                    or now() - job.finished_at < keep or not job.spec.get("_package"):
                continue
            if self.blobs is not None and hasattr(self.blobs, "delete"):
                self.blobs.delete(job.spec["_package"])
            (self.packages_dir / f"{job.id}.tar.gz").unlink(missing_ok=True)
            job.spec.pop("_package", None)
            self.store.update_job(job)
            removed += 1
        return removed

    def _load_package(self, job: Job) -> bytes:
        local = self.packages_dir / f"{job.id}.tar.gz"
        if local.is_file():
            return local.read_bytes()
        if self.blobs and job.spec.get("_package"):
            data = self.blobs.get(job.spec["_package"])
            if data:
                return data
        root = Path(job.spec.get("_root", ""))
        if root.is_dir():
            return build_package(root, limit=self._package_limit()[0])
        raise AdapterError("job package not found (no local copy and no R2 copy)")

    @staticmethod
    def _spec(job: Job) -> JobSpec:
        return JobSpec.model_validate({k: v for k, v in job.spec.items() if not k.startswith("_")})

    # ---- dispatch ------------------------------------------------------------------------------
    def stats(self) -> dict[str, ProviderStats]:
        if self._stats is None or time.monotonic() - self._stats[0] > 300:
            self._stats = (time.monotonic(), compute_stats(self.store))
        return self._stats[1]

    def _busy(self) -> dict[str, int]:
        busy: dict[str, int] = {}
        for a in self.store.list_active_attempts():
            busy[a.provider_id] = busy.get(a.provider_id, 0) + 1
        return busy

    def _fill_parallel(self, job: Job) -> int:
        """Dispatch queued shards of a job up to its max_parallel."""
        spec = self._spec(job)
        limit = spec.shard.max_parallel if spec.shard else 1
        shards = self.store.list_shards(job.id)
        running = sum(1 for s in shards if s.status == JobStatus.RUNNING)
        started = 0
        for shard in shards:
            if running >= limit:
                break
            if shard.status != JobStatus.QUEUED:
                continue
            job = self.store.get_job(job.id)
            if job.status in (JobStatus.AWAITING_APPROVAL, JobStatus.PAUSED, JobStatus.CANCELLED):
                break
            if self._dispatch(job, shard, self._excluded(shard)) is None:
                break  # nothing available right now; the scheduler retries on the next tick
            running += 1
            started += 1
        return started

    def _dispatch(self, job: Job, shard: Shard, exclude: set[str] | None = None) -> Attempt | None:
        if self.handoff:  # only the cloud service starts machines
            self.wake_cloud()
            return None
        exclude = set(exclude or ())
        # Re-read: a pause/cancel or another scheduler may have acted since the caller loaded the job.
        current = self.store.get_job(job.id)
        if current.status in (JobStatus.PAUSED, JobStatus.CANCELLED, JobStatus.DONE, JobStatus.FAILED,
                              JobStatus.AWAITING_APPROVAL, JobStatus.NEEDS_ATTENTION):
            job.status = current.status
            return None
        only = current.estimate.get("only")  # a retry after an error goes back to the same provider, no other
        if only:
            exclude = (exclude | {p.id for p in self.store.list_providers()}) - {only}
        attempts = self.store.list_attempts(shard.id)
        if any(not a.status.terminal for a in attempts):
            return None  # this part is already running somewhere
        saved = self._results_saved(job, shard, strict=True) if attempts else False
        if saved is None:
            return None  # storage did not answer: never risk running finished work again; retry next pass
        if saved:  # finished earlier: deliver it, do not run it again
            last = max(attempts, key=lambda a: a.started_at)
            self._complete_shard(job, shard, last, self.store.get_provider(last.provider_id), None)
            return None
        spec = self._spec(job)
        secrets, missing = credentials.job_secrets(spec.secrets)
        if missing:  # not on the machine that dispatches (the cloud service needs `tierhopper secret set` again)
            if job.estimate.get("secret_missing") != missing:
                fresh_job = self.store.get_job(job.id)
                fresh_job.estimate["secret_missing"] = job.estimate["secret_missing"] = missing
                self.store.update_job(fresh_job)
                self._event(job, "secret_missing", names=missing)
            return None
        if job.estimate.get("secret_missing"):
            fresh_job = self.store.get_job(job.id)
            fresh_job.estimate.pop("secret_missing", None)
            job.estimate.pop("secret_missing", None)
            self.store.update_job(fresh_job)
        providers = self.store.list_providers()
        if not any(a.external_ref for a in attempts):
            # Not started yet: size the job with what is known today, not with the estimate made when it was
            # sent (history and the speed table may have been corrected while it waited).
            sized, _ = self._t4_hours(spec, self.stats())
            if sized is not None and sized != job.estimate.get("t4_hours"):
                fresh_job = self.store.get_job(job.id)
                fresh_job.estimate["t4_hours"] = job.estimate["t4_hours"] = sized
                self.store.update_job(fresh_job)
        # A fresh balance at the moment of choosing: a number from ten minutes ago can already be spent.
        self.refresh_stale_credits(timedelta(minutes=2))
        credits = {p.id: self.store.latest_credit(p.id) for p in providers}
        allow_paid = bool(job.spec.get("_allow_paid"))
        left = (job.estimate.get("t4_hours") or 0) * (1 - shard.progress) or None  # what is still to do
        candidates, rejected = plan_route(spec, providers, credits, exclude=exclude, allow_paid=allow_paid,
                                   stats=self.stats(), busy=self._busy(), t4_hours=left,
                                   committed=self._committed(), package_bytes=job.spec.get("_package_bytes"),
                                   storage=self.blobs is not None)
        package = None
        failures: dict[str, str] = {}
        for a in attempts:
            if a.end_reason and a.end_reason != EndReason.COMPLETED and a.external_ref:
                # A run withdrawn from a provider's queue never had a machine: say that, not "taken back".
                failures[self.store.get_provider(a.provider_id).name] = (
                    NO_GPU_IN_TIME if (a.message or "").startswith(NO_GPU_PREFIX) else WHY.get(a.end_reason, "stopped"))
        choice = job.spec.get("_paid_choice") if allow_paid else None
        choice_failed = False
        for cand in candidates:
            paid = cand.provider.kind == ProviderKind.PAID
            if paid and choice:  # only the provider and GPU the owner chose
                gpu = next((g for g in [cand.gpu, *cand.options] if g.type == choice["gpu"]), None)
                if cand.provider.id != choice["provider"] or gpu is None:
                    continue
                if choice.get("usd_per_hour"):  # the price the owner approved, not today's catalog price
                    gpu = gpu.model_copy(update={"usd_per_hour": choice["usd_per_hour"]})
                cand = dataclasses.replace(cand, gpu=gpu)
            if paid:  # the monthly cap holds at every dispatch, not only when asking
                cost, spent = self._paid_cost(job, shard, cand), self.month_spent_usd(cand.provider.id)
                if spent + cost > cand.provider.spend_cap_usd:
                    self._event(job, "spend_cap", provider=cand.provider.id, spent=spent,
                                cap=cand.provider.spend_cap_usd)
                    continue
            attempt = Attempt(shard_id=shard.id, provider_id=cand.provider.id, gpu_type=cand.gpu.type,
                              progress_start=shard.progress)
            # Claim the part before starting anything: several TierHopper processes (this computer, the cloud
            # scheduler, a watch command) may see the same waiting part at the same moment, and only one of
            # them may start a machine for it.
            self.store.create_attempt(attempt)
            if not self._won_the_part(shard, attempt):
                return None
            try:
                package = package or self._load_package(job)
                plan = AttemptPlan(attempt_id=attempt.id, job_id=job.id, spec=spec, package=package, gpu=cand.gpu,
                                   runner_config=self._runner_config(job, shard, attempt, cand.provider, spec),
                                   package_url=self._package_url(job),
                                   inline_limit=int(cand.provider.limits.package_inline_mb * 2**20),
                                   gpu_fallbacks=[g.type for g in cand.alternatives], secrets=secrets)
                attempt.external_ref = self.adapter(cand.provider).submit(plan)
                started_on = attempt.external_ref.get("gpu")  # the provider refused the first choice
                if started_on and started_on != attempt.gpu_type and started_on in {g.type for g in cand.alternatives}:
                    attempt.gpu_type = started_on
                if "ingest_url" in plan.runner_config:  # this runner reports in: its silence means something
                    attempt.external_ref = {**attempt.external_ref, "beats": True}
            except AdapterError as e:
                self._release_claim(attempt)
                exclude.add(cand.provider.id)
                failures[cand.provider.name] = "could not start the job"
                choice_failed = choice_failed or (paid and bool(choice))
                self._event(job, "submit_failed", provider=cand.provider.id, error=str(e)[:500])
                with contextlib.suppress(Exception):  # a broken login should not wait for the morning check
                    self.check_providers([cand.provider.id], retry_after_s=5)
                continue
            except Exception:
                self._release_claim(attempt)  # never leave a claim behind that blocks the part
                raise
            self.store.update_attempt(attempt)
            if paid:  # an approval pays for one run: any later paid run (another part, a hop) asks again
                job.spec["_allow_paid"] = False
                job.spec.pop("_paid_choice", None)
            shard.status = JobStatus.RUNNING
            self.store.update_shard(shard)
            job.status = JobStatus.RUNNING
            job.started_at = job.started_at or now()
            if only and not any(s.status == JobStatus.QUEUED for s in self.store.list_shards(job.id)):
                job.estimate.pop("only", None)  # every part is back where it was: later moves are free again
            self.store.update_job(job)
            self._event(job, "attempt_started", attempt=attempt, provider=cand.provider.id, gpu=attempt.gpu_type,
                        resume=shard.checkpoint_key is not None)
            return attempt
        if any(not a.status.terminal for a in self.store.list_attempts(shard.id)):
            return None  # another process started this part meanwhile: never mark it waiting
        # The machine the owner approved is no longer for rent at that price: ask again with today's prices
        # instead of waiting for it forever.
        if choice_failed and self._choice_gone(job):
            gone = self.store.get_provider(choice["provider"])
            if self._ask_for_paid(job, shard, spec, providers, credits, exclude - {gone.id},
                                  {k: v for k, v in failures.items() if k != gone.name}):
                return None
        if not allow_paid and self._ask_for_paid(job, shard, spec, providers, credits, exclude, failures):
            return None
        shard.status = JobStatus.QUEUED
        self.store.update_shard(shard)
        others_running = any(s.status == JobStatus.RUNNING for s in self.store.list_shards(job.id))
        if job.status not in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.AWAITING_APPROVAL) \
                and not others_running:
            job.status = JobStatus.QUEUED
            self.store.update_job(job)
        why = waiting_why(rejected, providers)
        if why != job.estimate.get("waiting_why"):  # say why it waits, where the owner and the caller look
            fresh_job = self.store.get_job(job.id)
            fresh_job.estimate["waiting_why"] = job.estimate["waiting_why"] = why
            self.store.update_job(fresh_job)
        self._event(job, "waiting", tried=sorted(exclude))
        return None

    def _won_the_part(self, shard: Shard, mine: Attempt) -> bool:
        """True if this process may start the part. Every process that wants it writes its claim first and
        then looks: the earliest claim wins, the others withdraw without starting a machine."""
        claims = [a for a in self.store.list_attempts(shard.id) if not a.status.terminal]
        first = min(claims, key=lambda a: (a.started_at, a.id)) if claims else mine
        if first.id == mine.id:
            return True
        self._release_claim(mine)
        return False

    def _release_claim(self, attempt: Attempt) -> None:
        attempt.status, attempt.end_reason, attempt.ended_at = AttemptStatus.CANCELLED, EndReason.CANCELLED, now()
        attempt.message = "not started: withdrawn"
        self.store.finish_attempt(attempt)

    def _choice_gone(self, job: Job) -> bool:
        """The approved paid machine has been unavailable for CHOICE_TTL: withdraw the approval (nothing ran,
        nothing was spent) so the owner chooses again."""
        approval = job.estimate.get("approval") or {}
        approved = approval.get("approved_at")
        if not approved or now() - datetime.fromisoformat(approved) < CHOICE_TTL:
            return False
        gone = job.spec.pop("_paid_choice", None)
        job.spec["_allow_paid"] = False
        job.estimate["approval"] = {}
        self.store.update_job(job)
        self._event(job, "choice_gone", choice=gone)
        return True

    def _live_gpu(self, provider: Provider, gpu: GpuOffer, spec: JobSpec) -> GpuOffer | None:
        """On a marketplace (Vast.ai) the GPU at the price it rents for now; None when none is for rent.
        Providers with fixed prices keep their catalog price."""
        probe = getattr(self.adapter(provider), "market_price", None)
        if probe is None:
            return gpu
        key = (provider.id, gpu.type, spec.gpu.count, spec.disk_gb)
        seen = self._prices.get(key)
        if seen and now() - seen[0] < PRICE_TTL:
            price = seen[1]
        else:
            try:
                price = probe(gpu.type, spec.gpu.count, spec.disk_gb)
            except Exception:  # noqa: BLE001 - no answer: the catalog price, as before
                return gpu
            self._prices[key] = (now(), price)
        return None if price is None else gpu.model_copy(update={"usd_per_hour": price})

    def _ask_for_paid(self, job: Job, shard: Shard, spec: JobSpec, providers: list[Provider],
                      credits: dict, exclude: set[str], failures: dict[str, str] | None = None) -> bool:
        """No free provider can take the shard: ask to continue on a paid one (never automatic)."""
        if job.status == JobStatus.AWAITING_APPROVAL or (job.estimate.get("approval") or {}).get("denied_at"):
            return False
        paid, _ = plan_route(spec, providers, credits, exclude=exclude, allow_paid=True, busy=self._busy(),
                             package_bytes=job.spec.get("_package_bytes"), storage=self.blobs is not None)
        paid = [c for c in paid if c.provider.kind == ProviderKind.PAID]
        if not paid:
            return False
        # A free provider that is only busy will free up: wait for it instead of asking to pay.
        free_later, why_not = plan_route(spec, providers, credits, exclude=exclude, allow_paid=False,
                                         t4_hours=job.estimate.get("t4_hours"), committed=self._committed(),
                                         package_bytes=job.spec.get("_package_bytes"),
                                   storage=self.blobs is not None)
        if free_later:
            return False
        failures = {**self._why_not_free(why_not, providers, credits), **(failures or {})}
        options = []
        for cand in paid:  # every provider and GPU that can run it, within each provider's monthly cap
            spent = self.month_spent_usd(cand.provider.id)
            for listed in cand.options or [cand.gpu]:
                gpu = self._live_gpu(cand.provider, listed, spec)
                if gpu is None:
                    continue  # none for rent right now: never offer what cannot start
                option = self._paid_estimate(job, shard, cand.provider, gpu)
                if spent + option["usd"] <= cand.provider.spend_cap_usd:
                    options.append(option)
        if not options:
            best = paid[0]
            self._event(job, "spend_cap", provider=best.provider.id, spent=self.month_spent_usd(best.provider.id),
                        cap=best.provider.spend_cap_usd)
            return False
        options = sorted(options, key=lambda o: (o["usd"], o["hours"]))[:PAID_OPTIONS]
        best = options[0]
        shard.status = JobStatus.QUEUED
        self.store.update_shard(shard)
        self._request_approval(job, paid_reason(failures or {}, best["provider_name"], best["usd"]),
                               paid={"provider": best["provider"], "gpu": best["gpu"], "usd": best["usd"],
                                     "options": options})
        return True

    @staticmethod
    def _why_not_free(rejected: list, providers: list[Provider], credits: dict) -> dict[str, str]:
        """Why each free provider cannot take the job now, by provider name, in the owner's terms."""
        by_id = {p.id: p for p in providers}
        out: dict[str, str] = {}
        for r in rejected:
            p = by_id.get(r.provider_id)
            if p is None or p.kind == ProviderKind.PAID or p.status not in (ProviderStatus.ACTIVE,
                                                                           ProviderStatus.UNAVAILABLE):
                continue
            if r.reason == "already tried for this job":
                continue  # what happened there is told by the attempt itself
            text = r.reason
            if r.reason.startswith("no GPU with"):
                text = "has " + r.reason  # "has no GPU with 40 GB+"
            elif r.reason.startswith("not answering"):
                text = "is not working right now"
            elif "credit" in r.reason:
                snap = credits.get(p.id)
                until = f" until {snap.expires_at:%b} {snap.expires_at.day}" if snap and snap.expires_at else ""
                text = (r.reason if "does not cover" in r.reason else "has no free credit left") + until
            out[p.name] = text
        return out

    def _paid_cost(self, job: Job, shard: Shard, cand: Candidate) -> float:
        return self._paid_estimate(job, shard, cand.provider, cand.gpu)["usd"]

    def _paid_estimate(self, job: Job, shard: Shard, provider: Provider, gpu: GpuOffer) -> dict[str, Any]:
        """Price and time of what is left of the job on this paid GPU. Without a size estimate, the job's
        whole time limit: the most it can cost (upper_bound)."""
        t4 = job.estimate.get("t4_hours")
        if t4:
            hours, upper = t4 * (1 - shard.progress) / speed_of(gpu, self.stats().get(provider.id)), False
        else:
            hours, upper = self._spec(job).timeout_minutes / 60, True
        return {"provider": provider.id, "provider_name": provider.name, "gpu": gpu.type,
                "usd_per_hour": gpu.usd_per_hour, "hours": round(hours, 2),
                "usd": round(hours * gpu.usd_per_hour, 2), "upper_bound": upper}

    def _package_url(self, job: Job) -> str | None:
        if not (self.blobs and job.spec.get("_package")):
            return None
        return self.blobs.presign_get(job.spec["_package"], timedelta(hours=26))

    def _runner_config(self, job: Job, shard: Shard, attempt: Attempt, provider: Provider,
                       spec: JobSpec) -> dict[str, Any]:
        budget = timedelta(minutes=spec.timeout_minutes)
        if provider.max_session_hours:
            budget = min(budget, timedelta(hours=provider.max_session_hours))
        # The job's time starts when its machine does: the runner counts these seconds from its own start. Time
        # spent before that (a provider's queue, a slow boot) is not the job's and must not be taken from it.
        budget -= min(SESSION_MARGIN, budget / 4)
        cfg: dict[str, Any] = {
            "attempt_id": attempt.id,
            "entrypoint": spec.entrypoint,
            "outputs": spec.outputs,
            "progress_file": spec.progress_file,
            "checkpoint_dir": spec.checkpoint.dir if spec.checkpoint else None,
            "checkpoint_every_s": (spec.checkpoint.every_minutes * 60) if spec.checkpoint else 600,
            "budget_s": int(budget.total_seconds()),
            "env": {"TH_JOB_ID": job.id, "TH_SHARD_INDEX": str(shard.idx), "TH_SHARD_COUNT": str(shard.total),
                    **({} if spec.cuda_compiler else NO_COMPILER_ENV)},
            "items": shard.items,
            "serve": spec.serve.model_dump() if spec.serve else None,
            "urls": {},
        }
        if self.blobs:
            keys, ttl = Keys(job.id), budget + timedelta(hours=2)
            urls = {"results_put": self.blobs.presign_put(keys.results(shard.idx), ttl),
                    "log_put": self.blobs.presign_put(Keys.log(attempt.id), ttl)}
            if spec.checkpoint:
                urls["ckpt_get"] = self.blobs.presign_get(keys.checkpoint(shard.idx), ttl)
                urls["ckpt_put"] = self.blobs.presign_put(keys.checkpoint(shard.idx), ttl)
            cfg["urls"] = urls
        ingest_url, secret = credentials.get_secret("control", "ingest_url"), ingest.ingest_secret()
        if ingest_url and secret:
            cfg["ingest_url"] = ingest_url
            cfg["ingest_token"] = ingest.token_for(attempt.id, secret)
        return cfg

    # ---- heartbeats (control-plane ingest endpoint) --------------------------------------------
    def handle_heartbeat(self, body: dict[str, Any], token: str) -> dict[str, Any]:
        secret = ingest.ingest_secret()
        attempt_id = str(body.get("attempt_id") or "")
        if not secret or not ingest.verify(attempt_id, token, secret):
            return {"ok": False, "error": "unauthorized"}
        try:
            attempt = self.store.get_attempt(attempt_id)
        except NotFound:
            return {"ok": False, "error": "unknown attempt"}
        if attempt.status.terminal:
            # The run was withdrawn or finished elsewhere: a machine that only now reports in must not do the
            # work a second time.
            return {"ok": True, "ignored": True, "stop": body.get("kind") == "started"}
        shard = self.store.get_shard(attempt.shard_id)
        job = self.store.get_job(shard.job_id)
        attempt.external_ref = {**attempt.external_ref, "heard": True}  # the runner is alive on a machine
        kind = body.get("kind")
        progress, guessed = body.get("progress"), False
        lines = [str(x) for x in (body.get("lines") or body.get("tail") or [])]
        declared = (job.spec or {}).get("progress")
        if isinstance(declared, dict):  # the contract: the job reports the whole job through tierhopper_job
            sent = body.get("counter") if isinstance(body.get("counter"), dict) else parse_report(lines)
            counter = None
            if sent and isinstance(sent.get("done"), int) and isinstance(sent.get("total"), int) \
                    and sent["total"] >= 1 and 0 <= sent["done"] <= sent["total"]:
                counter = {"done": sent["done"], "total": sent["total"], "unit": declared.get("unit") or "items"}
        elif declared is None:  # sent before the contract existed: "page 37 of 150" in free text
            counter = parse_counter(lines)
        else:  # `progress: none`
            counter = None
        step = parse_step(lines)
        if step:  # what a library bar shows right now: the current step, never the whole job
            steps = dict(job.estimate.get("steps") or {})
            steps[str(shard.idx)] = {**step, "at": now().isoformat()}
            job.estimate["steps"] = steps
        if counter:  # "37 of 150 pages", reported by the job itself
            counters = dict(job.estimate.get("counters") or {})
            counters[str(shard.idx)] = counter
            job.estimate["counters"] = counters
            if not isinstance(progress, int | float):
                # Printed by the job; only the end of the job makes it 100%.
                progress, guessed = min(counter["done"] / counter["total"], 0.99), True
        if isinstance(progress, int | float):
            body = {**body, "progress": progress}
        self._record_telemetry(attempt.id, body)
        if isinstance(progress, int | float):
            attempt.progress_end = float(progress)
            # A guessed value follows the job's latest bar (a job prints several: "5/5" loading, then "0/600").
            shard.progress = float(progress) if guessed else max(shard.progress, float(progress))
        actual = match_gpu(str(body.get("gpu_name") or ""), body.get("vram_total_mb"),
                           self.store.get_provider(attempt.provider_id).gpu_catalog)
        if actual and actual != attempt.gpu_type and attempt.gpu_type not in ("T4x2", "L4x2"):
            attempt.gpu_type = actual  # the provider gave a different GPU from our preference list
        if kind == "started" and isinstance(body.get("env"), dict):
            # The machine as the runner measured it: kept with the run, and it is what `tierhopper env` shows.
            attempt.external_ref = {**attempt.external_ref, "env": body["env"]}
        if kind == "started" and attempt.status != AttemptStatus.RUNNING:
            attempt.status = AttemptStatus.RUNNING
            self._event(job, "attempt_running", attempt=attempt, resumed=bool(body.get("resumed")))
        elif kind == "checkpoint":
            shard.checkpoint_key = Keys(job.id).checkpoint(shard.idx)
            shard.checkpoint_at = now()
            self._event(job, "checkpoint", attempt=attempt, bytes=body.get("checkpoint_bytes"),
                        progress=shard.progress)
        elif kind == "exit":
            reason = str(body.get("reason") or "")
            if reason in EndReason._value2member_map_:
                attempt.end_reason = EndReason(reason)
            if isinstance(body.get("seconds"), int | float):
                attempt.gpu_seconds = float(body["seconds"])
            tail = body.get("tail") or []
            attempt.message = redact("\n".join(str(x) for x in tail))[-2000:] or attempt.message
            self._event(job, "runner_exit", attempt=attempt, reason=reason, exit_code=body.get("exit_code"))
        with contextlib.suppress(NotFound):
            if self.store.get_attempt(attempt.id).status.terminal:
                return {"ok": True, "ignored": True}  # a scheduler finished it meanwhile: do not bring it back
        self.store.update_attempt(attempt)
        self.store.update_shard(shard)
        shards = self.store.list_shards(job.id)
        counters, steps = job.estimate.get("counters"), job.estimate.get("steps")
        job = self.store.get_job(job.id)  # fresh: keep any status/approval written meanwhile, change progress only
        job.progress = round(sum(s.progress for s in shards) / max(len(shards), 1), 4)
        if counters:
            job.estimate["counters"] = counters
        if steps:
            job.estimate["steps"] = steps
        self.store.update_job(job)
        if kind == "exit" and attempt.end_reason == EndReason.COMPLETED and self._results_saved(job, shard):
            # Tell the user now, not at the next scheduler pass; the scheduler retries if this fails.
            with contextlib.suppress(Exception):
                self._poll_attempt(self.store.get_job(job.id), self.store.get_shard(shard.id), attempt)
        return {"ok": True}

    def _results_saved(self, job: Job, shard: Shard, strict: bool = False) -> bool | None:
        """The runner uploads results only when the work completed: their presence means the shard is done.
        strict: None when storage cannot be reached (the caller must not assume either way)."""
        if not self.blobs:
            return False
        try:
            return self.blobs.exists(Keys(job.id).results(shard.idx))
        except Exception:  # noqa: BLE001 - storage unreachable
            return None if strict else False

    def _record_telemetry(self, attempt_id: str, body: dict[str, Any]) -> None:
        """Best effort: telemetry must never block job state updates, and metrics must not block logs."""
        with contextlib.suppress(Exception):
            values: dict[str, Any] = {}
            for key in ("gpu_util", "progress"):
                if isinstance(body.get(key), int | float):
                    values[key] = float(body[key])
            for key in ("vram_used_mb", "vram_total_mb"):  # integer columns
                if isinstance(body.get(key), int | float):
                    values[key] = int(body[key])
            if values:
                self.store.add_metric(attempt_id, values)
        with contextlib.suppress(Exception):
            lines = [redact(str(x)) for x in (body.get("lines") or body.get("tail") or [])][-50:]
            self.store.add_log_lines(attempt_id, lines)

    # ---- polling and hops ----------------------------------------------------------------------
    def tick(self) -> dict[str, int]:
        """One scheduler pass: poll running attempts, hop where needed, dispatch waiting shards."""
        polled = dispatched = errors = 0
        if self.handoff:  # the cloud service makes the passes; here, only ask it to make one now
            self.wake_cloud()
            return {"polled": 0, "dispatched": 0, "errors": 0}
        with contextlib.suppress(Exception):  # housekeeping must never block scheduling
            self.store.prune_telemetry(now() - timedelta(days=14))
        with contextlib.suppress(Exception):
            self.prune_packages()
        self.refresh_stale_credits()
        self.check_if_stale()
        with contextlib.suppress(Exception):  # an unavailable provider comes back as soon as it answers
            down = [p.id for p in self.store.list_providers() if p.status == ProviderStatus.UNAVAILABLE]
            if down:
                self.check_providers(down, retry_after_s=0)
        active: dict[str, list[Attempt]] = {}
        for a in self.store.list_active_attempts():
            active.setdefault(a.shard_id, []).append(a)
        for job in self.store.list_jobs(limit=200):
            if job.status in (JobStatus.DONE, JobStatus.FAILED):
                continue
            try:
                shards = self.store.list_shards(job.id)
                if job.status in (JobStatus.PAUSED, JobStatus.CANCELLED, JobStatus.NEEDS_ATTENTION):
                    # Something started while the job was being paused: stop it (a pod would bill forever).
                    for shard in shards:
                        for attempt in active.get(shard.id, []):
                            self._stop_attempt(job, attempt)
                    continue
                if job.estimate.get("handed_over"):
                    self._start_handed_over(job)
                    continue
                if job.status == JobStatus.AWAITING_APPROVAL and self._free_after_all(job, shards):
                    job = self.store.get_job(job.id)  # asked to pay while a free GPU fits: back in line, free
                for shard in shards:  # a part whose results are saved is finished, whatever else was going on
                    if shard.status != JobStatus.DONE and not active.get(shard.id) \
                            and self._results_saved(job, shard):
                        tried = self.store.list_attempts(shard.id)
                        if tried:
                            last = max(tried, key=lambda a: a.started_at)
                            self._complete_shard(job, shard, last, self.store.get_provider(last.provider_id), None)
                            if job.status == JobStatus.AWAITING_APPROVAL:
                                job = self.store.get_job(job.id)
                                job.estimate["approval"] = {**(job.estimate.get("approval") or {}),
                                                            "withdrawn": "the work had already finished"}
                                job.status = JobStatus.DONE if all(
                                    s.status == JobStatus.DONE for s in self.store.list_shards(job.id)) \
                                    else JobStatus.QUEUED
                                self.store.update_job(job)
                            job = self.store.get_job(job.id)
                for shard in shards:
                    for attempt in active.get(shard.id, []):  # awaiting approval too: running parts still finish
                        self._poll_attempt(job, shard, attempt)
                        polled += 1
                        job = self.store.get_job(job.id)
                shards = self.store.list_shards(job.id)
                if shards and all(s.status == JobStatus.DONE for s in shards) and job.status not in (
                        JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
                    job.status, job.finished_at, job.progress = JobStatus.DONE, now(), 1.0  # two parts ended together
                    self.store.update_job(job)
                    self._event(job, "done", results=job.results_prefix)
                    if self.notifier:
                        self.notifier.job_done(job, self.done_summary(job))
                    continue
                if job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
                    dispatched += self._fill_parallel(job)
            except Exception as e:  # noqa: BLE001 - one broken job must not stall the others
                errors += 1
                with contextlib.suppress(Exception):
                    self._event(job, "tick_error", error=redact(f"{type(e).__name__}: {e}")[:300])
        return {"polled": polled, "dispatched": dispatched, "errors": errors}

    def _stop_attempt(self, job: Job, attempt: Attempt) -> None:
        with contextlib.suppress(Exception):
            self.adapter(self.store.get_provider(attempt.provider_id)).cancel(attempt.external_ref)
        attempt.status, attempt.end_reason, attempt.ended_at = AttemptStatus.CANCELLED, EndReason.CANCELLED, now()
        if self.store.finish_attempt(attempt):
            self._event(job, "attempt_stopped", attempt=attempt, reason="job is " + job.status.value)

    def refresh_job(self, job_id: str) -> Job:
        job = self.store.get_job(job_id)
        for shard in self.store.list_shards(job.id):
            for attempt in self.store.list_attempts(shard.id):
                if not attempt.status.terminal:
                    self._poll_attempt(job, shard, attempt)
                    job = self.store.get_job(job_id)
        return self.store.get_job(job_id)

    def _excluded(self, shard: Shard) -> set[str]:
        return {a.provider_id for a in self.store.list_attempts(shard.id)
                if a.end_reason and HOP_RULES.get(a.end_reason, (False, False))[1]
                and not a.external_ref.get("program_error")}  # the provider did its part: see _hold

    @staticmethod
    def _classify(state_status: AttemptStatus, message: str | None) -> EndReason:
        if state_status == AttemptStatus.SUCCEEDED:
            return EndReason.COMPLETED
        if state_status in (AttemptStatus.CANCELLED, AttemptStatus.LOST):
            return EndReason.PREEMPTED  # stopped by the provider (the user's own pause/cancel never gets here)
        said = re.findall(r"job ended: (\w+)", message or "")  # the runner's last line, also without heartbeats
        if said and said[-1] in EndReason._value2member_map_ and said[-1] != "completed":
            return EndReason(said[-1])
        if said:
            return EndReason.ERROR  # the job ran and failed: its log words are not the provider's billing
        text = (message or "").lower()
        if any(w in text for w in CREDIT_WORDS):
            return EndReason.CREDIT_EXHAUSTED
        return EndReason.ERROR

    def _poll_attempt(self, job: Job, shard: Shard, attempt: Attempt, hop: bool = True) -> None:
        if not attempt.external_ref:  # a claim: the process that wrote it is still starting the machine
            if now() - attempt.started_at > CLAIM_TTL:  # ...or died doing so: free the part
                self._release_claim(attempt)
                shard.status = JobStatus.QUEUED
                self.store.update_shard(shard)
            return
        provider = self.store.get_provider(attempt.provider_id)
        adapter = self.adapter(provider)
        # Heartbeats are written by the control plane: pick up what the runner reported since we last looked.
        with contextlib.suppress(NotFound):
            fresh = self.store.get_attempt(attempt.id)
            attempt.end_reason = attempt.end_reason or fresh.end_reason
            attempt.message = fresh.message or attempt.message
            attempt.progress_end = fresh.progress_end if fresh.progress_end is not None else attempt.progress_end
            attempt.gpu_seconds = fresh.gpu_seconds or attempt.gpu_seconds
            attempt.external_ref = {**attempt.external_ref, **fresh.external_ref}
            if fresh.status.terminal:
                attempt.status, attempt.ended_at = fresh.status, fresh.ended_at
                return
        if hop and self._left_waiting(job, shard, attempt, provider, adapter):
            return
        # The runner said "completed" and its results are saved: the work is done, whatever the provider says next.
        finished = attempt.end_reason == EndReason.COMPLETED and self._results_saved(job, shard)
        try:
            state = adapter.poll(attempt.external_ref)
        except Exception as e:  # noqa: BLE001
            if not finished:
                raise
            state = AttemptState(AttemptStatus.RUNNING, message=redact(str(e))[:300])
        if finished and state.status != AttemptStatus.SUCCEEDED:
            if not state.status.terminal:
                with contextlib.suppress(Exception):  # release the machine; the results are already safe
                    adapter.cancel(attempt.external_ref)
            state = AttemptState(AttemptStatus.SUCCEEDED, gpu_seconds=state.gpu_seconds, result=state.result,
                                 billed_usd=state.billed_usd)
        if not state.status.terminal:
            # Pods idle after the runner exits: stop them as soon as the runner reported its end. Any attempt
            # that overruns its budget is stopped too (never pay for an idle GPU, never wait forever).
            pod = not getattr(adapter, "terminates_on_exit", True)
            can_cancel = getattr(adapter, "can_cancel", True)
            # Kaggle cannot be stopped from outside and may queue: give it its whole session before giving up.
            grace = timedelta(minutes=30) if can_cancel else timedelta(hours=(provider.max_session_hours or 12) + 1)
            overdue = (now() - attempt.started_at) > timedelta(minutes=self._spec(job).timeout_minutes) + grace
            # The runner already said how it ended (and it was not a success): believe it now, on any provider,
            # instead of waiting for a provider that may not answer us (the cloud scheduler cannot ask Modal).
            ended = attempt.end_reason is not None and attempt.end_reason != EndReason.COMPLETED
            if (pod and attempt.end_reason) or ended or overdue:
                try:
                    adapter.cancel(attempt.external_ref)
                except Exception as e:  # noqa: BLE001 - e.g. login expired: still end it, never stay stuck
                    if pod and not overdue:
                        raise  # a pod we cannot stop keeps billing: try again next pass
                    self._event(job, "stop_failed", attempt=attempt, error=redact(str(e))[:300])
                ok = attempt.end_reason == EndReason.COMPLETED
                if ok:
                    state = AttemptState(AttemptStatus.SUCCEEDED)
                elif overdue and not can_cancel:
                    state = AttemptState(AttemptStatus.LOST, message="no answer from the provider in time")
                else:
                    state = AttemptState(AttemptStatus.FAILED,
                                         message="stopped after exceeding its time budget" if overdue else None)
        if not state.status.terminal and shard.status != JobStatus.RUNNING:
            # A machine is working on this part: show it so even if another process wrote "waiting" meanwhile.
            shard.status = JobStatus.RUNNING
            self.store.update_shard(shard)
            fresh_job = self.store.get_job(job.id)
            if fresh_job.status == JobStatus.QUEUED:
                fresh_job.status, fresh_job.started_at = JobStatus.RUNNING, fresh_job.started_at or now()
                self.store.update_job(fresh_job)
        if state.status == attempt.status:
            return
        if not state.status.terminal:
            attempt.status = state.status
            self.store.update_attempt(attempt)
            self._event(job, "attempt_" + state.status.value, attempt=attempt)
            return

        # Terminal. A machine that bills until destroyed is destroyed now, whatever happened: "offline" or
        # "lost" can come back and keep billing with nobody watching it.
        if not getattr(adapter, "terminates_on_exit", True) and state.status != AttemptStatus.SUCCEEDED:
            try:
                adapter.cancel(attempt.external_ref)
            except Exception as e:  # noqa: BLE001 - never block the ending; the next pass tries again
                self._event(job, "stop_failed", attempt=attempt, error=redact(str(e))[:300])
                return
        # A reason reported by the runner (heartbeat) wins over the provider's view.
        # "error" said by the runner itself means the machine worked and the program on it failed: that is the
        # job's code or the environment TierHopper built, never the provider. Exact: the runner's own word.
        program_error = attempt.end_reason == EndReason.ERROR or bool(
            re.search(r"job ended: error\b", f"{state.message or ''}\n{attempt.message or ''}"))
        reason = attempt.end_reason or self._classify(state.status, state.message)
        if reason == EndReason.COMPLETED and state.status != AttemptStatus.SUCCEEDED:
            reason = self._classify(state.status, state.message)
        attempt.status = state.status
        attempt.end_reason = reason
        attempt.message = state.message or attempt.message
        attempt.ended_at = now()
        if state.gpu_seconds is not None:
            attempt.gpu_seconds = state.gpu_seconds
        elif not attempt.gpu_seconds:
            attempt.gpu_seconds = (attempt.ended_at - attempt.started_at).total_seconds()
        price = next((g.usd_per_hour for g in provider.gpu_catalog if g.type == attempt.gpu_type), 0.0)
        attempt.market_cost_usd = round(attempt.gpu_seconds / 3600 * price, 4)
        if state.billed_usd is not None:  # the provider's own number beats our estimate (startup time is billed too)
            attempt.market_cost_usd = round(max(state.billed_usd, attempt.market_cost_usd), 4)
        if provider.kind == ProviderKind.PAID:
            wall = (attempt.ended_at - attempt.started_at).total_seconds()
            billed_hours = max(wall, attempt.gpu_seconds) / 3600  # pods bill wall time
            rate = float(attempt.external_ref.get("cost_per_hr") or price)
            attempt.cost_usd = round(billed_hours * rate, 4)
        else:
            attempt.cost_usd = 0.0
        if not self.store.finish_attempt(attempt):
            return  # another process (Mac or cloud scheduler) already handled this ending

        if reason == EndReason.COMPLETED:
            self._complete_shard(job, shard, attempt, provider, state.result)
            return
        self._event(job, "attempt_ended", attempt=attempt, reason=reason.value,
                    message=(attempt.message or "")[-500:])
        if reason == EndReason.CANCELLED or not hop:
            job.status = JobStatus.CANCELLED if reason == EndReason.CANCELLED else JobStatus.FAILED
            job.finished_at = now()
            self.store.update_job(job)
            return
        if reason == EndReason.CREDIT_EXHAUSTED:
            last = self.store.latest_credit(provider.id)
            unit = last.unit if last else (CreditUnit.GPU_HOURS if provider.credit_model.type == "weekly_hours"
                                           else CreditUnit.USD)
            self.store.add_credit_snapshot(CreditSnapshot(provider_id=provider.id, remaining=0, unit=unit,
                                                          source=CreditSource.ESTIMATE,
                                                          expires_at=last.expires_at if last else None))
        if reason == EndReason.ERROR and program_error:
            self._hold(job, shard, attempt, provider)
            return
        attempts = [a for a in self.store.list_attempts(shard.id) if a.external_ref]  # machines really started
        errors = sum(1 for a in attempts if a.end_reason == EndReason.ERROR)
        if errors >= MAX_ERRORS or len(attempts) >= MAX_HOPS:
            job.status, job.finished_at = JobStatus.FAILED, now()
            self.store.update_job(job)
            self._event(job, "failed", reason=f"{errors} errors, {len(attempts)} attempts")
            if self.notifier:
                self.notifier.job_failed(job, attempt.message or "")
            return
        self._event(job, "hop", from_provider=provider.id, reason=reason.value,
                    resume_from=shard.checkpoint_key is not None)
        shard.status = JobStatus.QUEUED
        self.store.update_shard(shard)
        self._dispatch(job, shard, self._excluded(shard))

    def _hold(self, job: Job, shard: Shard, attempt: Attempt, provider: Provider) -> None:
        """The program failed on a machine that worked. Another provider would run the same program on the same
        kind of machine, so the job is not moved: it waits, with what it saved, until the cause is fixed, and
        `retry` sends it back to this same provider."""
        attempt.external_ref = {**attempt.external_ref, "program_error": True}
        self.store.update_attempt(attempt)
        last = error_line(attempt.message or "")
        job = self.store.get_job(job.id)
        if job.status in (JobStatus.PAUSED, JobStatus.CANCELLED, JobStatus.DONE, JobStatus.FAILED):
            return
        job.estimate["held"] = {"provider": provider.id, "at": now().isoformat(), "last_line": last[:300],
                                "saved": shard.checkpoint_key is not None}
        job.status = JobStatus.NEEDS_ATTENTION
        self.store.update_job(job)
        shard.status = JobStatus.QUEUED
        self.store.update_shard(shard)
        self._event(job, "held", attempt=attempt, provider=provider.id, last_line=last[:300])
        if self.notifier:
            self.notifier.job_held(job, provider.name, last)

    def retry(self, job_id: str, channel: str = "cli") -> dict[str, Any]:
        """Send a held job again to the provider it was on, from its last save. For after the cause is fixed."""
        job = self.store.get_job(job_id)
        held = job.estimate.get("held")
        if job.status != JobStatus.NEEDS_ATTENTION or not held:
            return {"job_id": job.id, "status": job.status.value,
                    "note": "Nothing to send again: this job is not held after an error."}
        job.estimate.pop("held")
        job.estimate["only"] = held["provider"]
        job.status = JobStatus.QUEUED
        self.store.update_job(job)
        self._event(job, "retried", channel=channel, provider=held["provider"])
        self._fill_parallel(job)
        return {"job_id": job.id, "status": self.store.get_job(job_id).status.value, "provider": held["provider"]}

    def _free_after_all(self, job: Job, shards: list[Shard]) -> bool:
        """A pending question to pay is withdrawn when a free GPU that has not had its turn can take the job
        (e.g. the question was asked by a process that still had old provider limits). Returns True if so."""
        request = job.estimate.get("approval") or {}
        if not request.get("paid") or request.get("approved_at") or request.get("denied_at"):
            return False
        waiting = [sh for sh in shards if sh.status == JobStatus.QUEUED]
        if not waiting:
            return False
        providers = self.store.list_providers()
        credits = {p.id: self.store.latest_credit(p.id) for p in providers}
        shard = waiting[0]
        free, _ = plan_route(self._spec(job), providers, credits,
                             exclude=self._excluded(shard) | self._queue_tried(job, shard), allow_paid=False,
                             stats=self.stats(), busy=self._busy(), t4_hours=job.estimate.get("t4_hours"),
                             committed=self._committed(), package_bytes=job.spec.get("_package_bytes"),
                             storage=self.blobs is not None)
        if not free:
            return False
        fresh = self.store.get_job(job.id)
        fresh.status, fresh.estimate["approval"] = JobStatus.QUEUED, {}
        self.store.update_job(fresh)
        self._event(fresh, "approval_withdrawn", reason=f"{free[0].provider.name} can run it free")
        return True

    def _queue_tried(self, job: Job, shard: Shard) -> set[str]:
        """Providers that gave this part no machine in time since the owner last chose to wait."""
        since = (job.estimate.get("approval") or {}).get("denied_at")
        return {a.provider_id for a in self.store.list_attempts(shard.id)
                if (a.message or "").startswith(NO_GPU_PREFIX) and a.ended_at
                and (not since or a.ended_at.isoformat() > since)}

    def _left_waiting(self, job: Job, shard: Shard, attempt: Attempt, provider: Provider,
                      adapter: ProviderAdapter) -> bool:
        """The provider accepted the run but has given it no machine. Two limits, both from the provider's data:
        past `start_minutes` the part moves if another free GPU can take it now (else it keeps its place);
        past `start_give_up_minutes` the run is withdrawn whatever else, so it stops holding the provider's
        slot, and the part goes back to the queue."""
        ref, limits = attempt.external_ref, provider.limits
        if not ref.get("beats") or ref.get("heard") or ref.get("machine") or attempt.end_reason:
            return False  # no way to know (no heartbeats), or the machine did report in
        waited = (now() - attempt.started_at).total_seconds() / 60
        give_up = waited >= limits.start_give_up_minutes
        if not give_up and (limits.start_minutes is None or waited < limits.start_minutes):
            return False
        try:  # the provider's own word first: a machine that is installing has not reported in yet, but it exists
            started = adapter.poll(ref).status not in (AttemptStatus.QUEUED, AttemptStatus.SUBMITTED)
        except Exception:  # noqa: BLE001 - no answer: judge by the heartbeats alone
            started = False
        if started:
            attempt.external_ref = {**ref, "machine": True}
            self.store.update_attempt(attempt)
            return False
        # Every free provider that already left this part in its queue during this wait is skipped, so the part
        # goes round the free ones once and then, with none left, the owner is asked about a paid machine.
        elsewhere = self._excluded(shard) | self._queue_tried(job, shard) | {provider.id}
        if not give_up:
            providers = self.store.list_providers()
            credits = {p.id: self.store.latest_credit(p.id) for p in providers}
            free, _ = plan_route(self._spec(job), providers, credits, exclude=elsewhere, allow_paid=False,
                                 stats=self.stats(), busy=self._busy(), t4_hours=job.estimate.get("t4_hours"),
                                 committed=self._committed(), package_bytes=job.spec.get("_package_bytes"),
                                 storage=self.blobs is not None)
            if not free:
                return False
        try:
            adapter.cancel(ref)
        except Exception as e:  # noqa: BLE001 - could not leave the queue: stay in it, never run the part twice
            if give_up:
                self._event(job, "stop_failed", attempt=attempt, error=redact(str(e))[:300])
            return False
        attempt.status, attempt.end_reason, attempt.ended_at = AttemptStatus.CANCELLED, EndReason.PREEMPTED, now()
        attempt.message = f"{NO_GPU_PREFIX}{provider.name} after {int(waited)} minutes in its queue"
        attempt.gpu_seconds = attempt.cost_usd = attempt.market_cost_usd = 0.0
        if not self.store.finish_attempt(attempt):
            return True  # another process already handled this attempt
        self._event(job, "attempt_ended", attempt=attempt, reason="no_gpu_in_time", message=attempt.message)
        self._event(job, "hop", from_provider=provider.id, reason="no_gpu_in_time",
                    resume_from=shard.checkpoint_key is not None)
        shard.status = JobStatus.QUEUED
        self.store.update_shard(shard)
        # Giving up does not ban the provider: with nowhere else to go, a fresh request there is the best left.
        self._dispatch(job, shard, elsewhere) or (give_up and self._dispatch(job, shard, self._excluded(shard)))
        return True

    def environments(self, days: int = 60) -> list[dict[str, Any]]:
        """The machine each provider last gave a job, as the runner measured it there (never assumed)."""
        latest: dict[tuple[str, str], Attempt] = {}
        for a in self.store.list_attempts_since(now() - timedelta(days=days)):
            if not (a.external_ref or {}).get("env"):
                continue
            key = (a.provider_id, a.gpu_type)
            if key not in latest or a.started_at > latest[key].started_at:
                latest[key] = a
        return [{"provider": p, "gpu": g, "measured_at": a.started_at.isoformat(), **a.external_ref["env"]}
                for (p, g), a in sorted(latest.items())]

    def done_summary(self, job: Job) -> dict[str, Any]:
        """What the owner wants to know when a job ends: how long, how much work, where it ran, what it cost."""
        attempts = sorted((a for s in self.store.list_shards(job.id) for a in self.store.list_attempts(s.id)),
                          key=lambda a: a.started_at)
        names = {p.id: p.name for p in self.store.list_providers()}
        ran_on: list[str] = []
        for a in attempts:
            if not a.gpu_seconds and a.end_reason != EndReason.COMPLETED:
                continue  # never got a machine there
            label = f"{names.get(a.provider_id, a.provider_id)} · {a.gpu_type}"
            if label not in ran_on:
                ran_on.append(label)
        totals: dict[str, list[int]] = {}
        for c in (job.estimate.get("counters") or {}).values():  # one counter per part
            done, total = totals.setdefault(c["unit"], [0, 0])
            totals[c["unit"]] = [done + c["done"], total + c["total"]]
        end = job.finished_at or now()
        return {
            "wall_seconds": (end - job.created_at).total_seconds(),
            "gpu_seconds": sum(a.gpu_seconds for a in attempts),
            "ran_on": ran_on,
            "attempts": len(attempts),
            "parts": len(self.store.list_shards(job.id)),
            "work": [f"{d} of {t} {unit}" for unit, (d, t) in totals.items()],
            "spent_usd": round(sum(a.cost_usd for a in attempts), 2),
            "saved_usd": round(sum(a.market_cost_usd for a in attempts if not a.cost_usd), 2),
        }

    def _complete_shard(self, job: Job, shard: Shard, attempt: Attempt, provider: Provider,
                        result: dict | None) -> None:
        dest = self.results_dir / job.id
        try:
            files = self._download_results(job, shard, dest)
            if files is None:  # no R2 copy: provider-native outputs
                files = self.adapter(provider).fetch_outputs(attempt.external_ref, dest, result=result)
        except Exception as e:  # noqa: BLE001
            files = []
            self._event(job, "fetch_failed", attempt=attempt, error=redact(str(e))[:300])
        shard.status, shard.progress = JobStatus.DONE, 1.0
        self.store.update_shard(shard)
        shards = self.store.list_shards(job.id)
        job.progress = round(sum(s.progress for s in shards) / len(shards), 4)
        job.results_prefix = str(dest)
        if all(s.status == JobStatus.DONE for s in shards):
            job.status, job.finished_at = JobStatus.DONE, now()
            self._event(job, "done", attempt=attempt, files=len(files), results=str(dest))
            if self.notifier:
                self.notifier.job_done(job, self.done_summary(job))
        self.store.update_job(job)

    def _download_results(self, job: Job, shard: Shard, dest: Path) -> list[Path] | None:
        if not self.blobs:
            return None
        data = self.blobs.get(Keys(job.id).results(shard.idx))
        if data is None:
            return None
        return extract_tar(data, dest if shard.total == 1 else dest / f"shard-{shard.idx}")

    # ---- results / status ----------------------------------------------------------------------
    def fetch_results(self, job_id: str, dest_dir: str | None = None, partial: bool = False) -> dict[str, Any]:
        job = self.refresh_job(job_id)
        dest = Path(dest_dir).expanduser() if dest_dir else self.results_dir / job.id
        manifest: list[dict[str, Any]] = []
        for shard in self.store.list_shards(job.id):
            files = self._download_results(job, shard, dest) if shard.status == JobStatus.DONE else None
            if files is None and shard.status == JobStatus.DONE and job.results_prefix:
                src = Path(job.results_prefix)
                files = [p for p in src.rglob("*") if p.is_file()] if src.is_dir() else []
                if dest_dir and files and src.resolve() != dest.resolve():  # local mode: copy where asked
                    target = dest if shard.total == 1 else dest / f"shard-{shard.idx}"
                    shutil.copytree(src, target, dirs_exist_ok=True)
                    files = [target / f.relative_to(src) for f in files]
            if files:
                manifest.append({"shard": shard.idx, "kind": "results", "files": [str(f) for f in files]})
            elif partial and self.blobs and shard.checkpoint_key:
                data = self.blobs.get(shard.checkpoint_key)
                if data:
                    got = extract_tar(data, dest / "partial" / f"shard-{shard.idx}")
                    manifest.append({"shard": shard.idx, "kind": "checkpoint", "files": [str(f) for f in got]})
        return {"job_id": job.id, "status": job.status.value, "dest": str(dest), "items": manifest}

    def list_jobs(self, status: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Recent jobs, newest first: enough to find a job id without touching the database."""
        rows = []
        for j in self.store.list_jobs(status=status, limit=max(1, min(int(limit), 100))):
            if j.name.startswith("smoke-"):
                continue
            counter = (j.estimate.get("counters") or {}).get("0")
            step = (j.estimate.get("steps") or {}).get("0") if j.status == JobStatus.RUNNING else None
            rows.append({"job_id": j.id, "name": j.name, "status": j.status.value, "progress": round(j.progress, 4),
                         "count": f"{counter['done']} of {counter['total']} {counter['unit']}" if counter else None,
                         "current_step": f"{step['label']} {step['done']} of {step['total']}" if step else None,
                         "created_at": j.created_at.isoformat(timespec="minutes"),
                         "finished_at": j.finished_at.isoformat(timespec="minutes") if j.finished_at else None})
        return {"jobs": rows}

    @staticmethod
    def _provider_log(job: Job) -> list[str]:
        """Output the provider kept for a finished job (local mode has no log storage of its own)."""
        folder = Path(job.results_prefix) / "_provider" if job.results_prefix else None
        if not folder or not folder.is_dir():
            return []
        lines: list[str] = []
        for path in sorted(folder.glob("*.log")):
            raw = path.read_text(errors="replace")
            try:  # Kaggle: a JSON list of {stream_name, time, data}
                lines += [ln for row in json.loads(raw) for ln in str(row.get("data", "")).splitlines()]
            except (ValueError, AttributeError, TypeError):
                lines += raw.splitlines()
        return lines

    def job_logs(self, job_id: str, lines: int = 80, contains: str | None = None) -> dict[str, Any]:
        """Latest output lines of each attempt of a job (full log from R2 once an attempt has ended)."""
        lines = max(1, min(int(lines), 400))
        job = self.store.get_job(job_id)
        out = []
        for shard in self.store.list_shards(job.id):
            for a in self.store.list_attempts(shard.id):
                text: list[str] = []
                source = "live"
                if a.status.terminal and self.blobs:
                    data = self.blobs.get(Keys.log(a.id))
                    if data:
                        text, source = data.decode(errors="replace").splitlines(), "full log"
                if not text:
                    text = self.store.list_log_lines(a.id, limit=400)
                if not text and a.status.terminal:
                    text = self._provider_log(job)
                    source = "provider log" if text else source
                if not text and a.message:
                    text, source = a.message.splitlines(), "last message"
                if contains:
                    needle = contains.lower()
                    text = [ln for ln in text if needle in ln.lower()]
                out.append({"shard": shard.idx, "provider": a.provider_id, "status": a.status.value,
                            "end_reason": a.end_reason.value if a.end_reason else None, "source": source,
                            "lines": [redact(ln)[:2000] for ln in text[-lines:]]})
        return {"job_id": job.id, "name": job.name, "status": job.status.value, "attempts": out}

    def job_status(self, job_id: str, refresh: bool = True) -> dict[str, Any]:
        job = self.refresh_job(job_id) if refresh and not self.handoff else self.store.get_job(job_id)
        stops = []
        for shard in self.store.list_shards(job.id):
            for a in self.store.list_attempts(shard.id):
                if not a.external_ref and a.status.terminal:
                    continue  # a claim that was withdrawn: no machine ever started
                stops.append({"shard": shard.idx, "provider": a.provider_id, "gpu": a.gpu_type,
                              "status": a.status.value, "end_reason": a.end_reason.value if a.end_reason else None,
                              "started_at": a.started_at.isoformat(),
                              "ended_at": a.ended_at.isoformat() if a.ended_at else None,
                              "progress": a.progress_end, "gpu_minutes": round(a.gpu_seconds / 60, 1),
                              "message": a.message[-800:] if a.message else None,
                              "link": a.external_ref.get("url")})
        shards = self.store.list_shards(job.id)
        events = [{"ts": e.ts.isoformat(), "type": e.type} for e in self.store.list_events(job.id, limit=15)]
        counted = list((job.estimate.get("counters") or {}).values())  # one per part, same unit
        counter = (f"{sum(c['done'] for c in counted)} of {sum(c['total'] for c in counted)} {counted[0]['unit']}"
                   if counted else None)
        step = (job.estimate.get("steps") or {}).get("0") if job.status == JobStatus.RUNNING else None
        return {"job_id": job.id, "name": job.name, "status": job.status.value, "progress": job.progress,
                "count": counter,
                "current_step": f"{step['label']} {step['done']} of {step['total']}" if step else None,
                "last_checkpoint": max((s.checkpoint_at for s in shards if s.checkpoint_at), default=None),
                "results": job.results_prefix, "stops": stops, "recent_events": events,
                "held": job.estimate.get("held") if job.status == JobStatus.NEEDS_ATTENTION else None,
                "waiting_for_secrets": job.estimate.get("secret_missing"),
                "waiting_why": job.estimate.get("waiting_why") if job.status == JobStatus.QUEUED else None}

    # ---- reports -------------------------------------------------------------------------------
    def usage_report(self, period: str = "week") -> dict[str, Any]:
        """GPU-hours per provider, credit left, failed/migrated jobs, real cost and savings."""
        days = {"week": 7, "month": 30, "all": 3650}.get(period, 7)
        since = now() - timedelta(days=days)
        attempts = self.store.list_attempts_since(since)
        providers = {p.id: p for p in self.store.list_providers()}
        per: dict[str, dict[str, Any]] = {}
        for a in attempts:
            row = per.setdefault(a.provider_id, {"gpu_hours": 0.0, "market_usd": 0.0, "spent_usd": 0.0,
                                                 "saved_usd": 0.0, "attempts": 0, "errors": 0, "hops_from": 0})
            row["saved_usd"] += 0.0 if a.cost_usd > 0 else a.market_cost_usd
            row["gpu_hours"] += a.gpu_seconds / 3600
            row["market_usd"] += a.market_cost_usd
            row["spent_usd"] += a.cost_usd
            row["attempts"] += 1
            row["errors"] += a.end_reason == EndReason.ERROR
            row["hops_from"] += a.end_reason in (EndReason.SESSION_LIMIT, EndReason.PREEMPTED,
                                                 EndReason.CREDIT_EXHAUSTED, EndReason.ERROR)
        rows = []
        for pid, p in providers.items():
            r = per.get(pid, {"gpu_hours": 0.0, "market_usd": 0.0, "spent_usd": 0.0, "saved_usd": 0.0,
                              "attempts": 0, "errors": 0, "hops_from": 0})
            snap = self.store.latest_credit(pid) if p.status == ProviderStatus.ACTIVE else None
            left = None
            if snap:
                left = f"{snap.remaining:.1f} h" if snap.unit == CreditUnit.GPU_HOURS else f"${snap.remaining:.2f}"
            rows.append({"provider": pid, "name": p.name, "status": p.status.value, "credit_left": left,
                         **{k: round(v, 3) if isinstance(v, float) else v for k, v in r.items()}})
        jobs = [j for j in self.store.list_jobs(limit=500) if j.created_at >= since]
        totals = {
            "gpu_hours": round(sum(r["gpu_hours"] for r in rows), 3),
            "spent_usd": round(sum(r["spent_usd"] for r in rows), 2),
            "saved_usd": round(sum(r["saved_usd"] for r in rows), 2),  # market value of free GPU time only
            "jobs_done": sum(j.status == JobStatus.DONE for j in jobs),
            "jobs_failed": sum(j.status == JobStatus.FAILED for j in jobs),
            "jobs_waiting": sum(j.status in (JobStatus.QUEUED, JobStatus.AWAITING_APPROVAL) for j in jobs),
            "hops": sum(r["hops_from"] for r in rows),
        }
        return {"period": period, "since": since.isoformat(), "totals": totals,
                "providers": sorted(rows, key=lambda r: -r["gpu_hours"])}

    def status_text(self, job_id: str | None = None) -> str:
        jobs = [self.store.get_job(job_id)] if job_id else self.store.list_jobs(limit=10)
        lines = []
        for j in jobs:
            label = {"running": "Running", "done": "Done", "awaiting_approval": "Needs your OK",
                     "queued": "Waiting in line", "paused": "Paused", "failed": "Stopped",
                     "cancelled": "Cancelled",
                     "needs_attention": "Held after an error"}.get(j.status.value, j.status.value)
            lines.append(f"{j.name}: {label} · {j.progress * 100:.0f}%")
        return "\n".join(lines) or "No jobs yet."

    def results_link(self, job_id: str) -> dict[str, Any]:
        """Presigned download of finished results, or of the latest checkpoint while running."""
        if not self.blobs:
            return {"error": "R2 is not configured"}
        job = self.store.get_job(job_id)
        links = []
        for shard in self.store.list_shards(job.id):
            key = Keys(job.id).results(shard.idx)
            kind = "results"
            if not self.blobs.exists(key):
                key, kind = shard.checkpoint_key, "checkpoint"
            if key and self.blobs.exists(key):
                links.append({"shard": shard.idx, "kind": kind,
                              "url": self.blobs.presign_get(key, timedelta(minutes=15))})
        return {"job_id": job.id, "links": links}

    def rerun(self, job_id: str, min_vram_gb: float | None = None, cheapest: bool = False) -> dict[str, Any]:
        """Run an existing job again as a new job (package reused from R2), optionally changing GPU needs."""
        source = self.store.get_job(job_id)
        spec = self._spec(source)
        if min_vram_gb:
            spec.gpu.min_vram_gb = float(min_vram_gb)
        if cheapest:
            spec.gpu.types = []  # routing already picks the cheapest GPU that fits on each provider
        package = self._load_package(source)
        job = Job(project_id=source.project_id, name=spec.name,
                  spec=spec.model_dump() | {"_root": source.spec.get("_root", "")}, spec_hash=spec.spec_hash(),
                  estimate={k: v for k, v in source.estimate.items() if k != "approval"})
        self._save_package(job, package)
        self.store.create_job(job)
        for shard in self.store.list_shards(source.id):
            self.store.create_shard(Shard(job_id=job.id, idx=shard.idx, total=shard.total, items=shard.items))
        self._event(job, "submitted", rerun_of=source.id)
        reason = self._approval_reason(job.estimate)
        if reason:
            self._request_approval(job, reason)
        else:
            self._fill_parallel(job)
        return {"job_id": job.id, "status": self.store.get_job(job.id).status.value}

    def command_snapshot(self) -> dict[str, Any]:
        """What the natural-language palette is allowed to know: names, states and credit. No secrets."""
        providers = {p.id: p for p in self.store.list_providers()}
        projects = []
        for j in self.store.list_jobs(limit=25):
            if j.name.startswith("smoke-"):
                continue
            projects.append({"id": j.id, "name": j.name, "status": j.status.value,
                             "progress": round(j.progress, 2),
                             "created": j.created_at.isoformat(timespec="minutes"),
                             "finished": j.finished_at.isoformat(timespec="minutes") if j.finished_at else None,
                             "needs_ok": (j.estimate.get("approval") or {}).get("reason")
                             if j.status == JobStatus.AWAITING_APPROVAL else None})
        credit = []
        for p in providers.values():
            if p.status != ProviderStatus.ACTIVE:
                continue
            snap = self.store.latest_credit(p.id)
            credit.append({"provider": p.name, "paid": p.kind == ProviderKind.PAID,
                           "left": round(snap.remaining, 2) if snap else None,
                           "unit": snap.unit.value if snap else None})
        report = self.usage_report("month")["totals"]
        return {"now": now().isoformat(timespec="minutes"), "projects": projects, "providers": credit,
                "this_month": {"gpu_hours": report["gpu_hours"], "saved_usd": report["saved_usd"],
                               "spent_usd": report["spent_usd"]}}

    def dashboard_action(self, job_id: str, action: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        option = args.get("option")
        handlers = {"approve": lambda: self.approve(job_id, channel="dashboard",
                                                    option=int(option) if isinstance(option, int) else None),
                    "deny": lambda: self.deny(job_id, channel="dashboard"),
                    "pause": lambda: self.pause(job_id, channel="dashboard"),
                    "resume": lambda: self.resume(job_id, channel="dashboard"),
                    "cancel": lambda: self.cancel(job_id, channel="dashboard"),
                    "retry": lambda: self.retry(job_id, channel="dashboard"),
                    "rerun": lambda: self.rerun(job_id, args.get("min_vram_gb"), bool(args.get("cheapest"))),
                    "results": lambda: self.results_link(job_id)}
        if action not in handlers:
            return {"error": f"unknown action {action}"}
        return handlers[action]()

    # ---- WhatsApp action links -----------------------------------------------------------------
    def handle_action(self, token: str, method: str) -> tuple[int, str]:
        from tierhopper import actions
        from tierhopper.notify import weekly_text

        key = actions.secret()
        payload = actions.read_token(token, key) if key else None
        if payload is None:
            return 403, actions.page("Link expired", "Ask for a new one from TierHopper.")
        action, job_id = payload["a"], payload.get("j")
        job = self.store.get_job(job_id) if job_id else None
        title = f"{action.title()} · {job.name}" if job else action.title()
        if action in ("status", "report"):
            text = self.status_text(job_id) if action == "status" else weekly_text(self.usage_report("week"))
            return 200, actions.page(title, "TierHopper", actions.pre(text))
        if method != "POST":
            what = (job.estimate.get("approval") or {}).get("reason", "") if job else ""
            return 200, actions.page(title, what or "Tap to confirm.", actions.confirm_form(token, action))
        handlers = {"approve": lambda: self.approve(job_id, channel="whatsapp"),
                    "deny": lambda: self.deny(job_id, channel="whatsapp"),
                    "pause": lambda: self.pause(job_id, channel="whatsapp"),
                    "resume": lambda: self.resume(job_id, channel="whatsapp")}
        result = handlers[action]()
        return 200, actions.page(title, f"Done — status is now {result['status']}.")

    # ---- connect -------------------------------------------------------------------------------
    def smoke_test(self, provider_id: str, timeout_s: int = 1200, poll_s: int = 15,
                   on_update: Callable[[str], None] = lambda _: None) -> tuple[bool, str]:
        """Run the built-in GPU smoke job on one provider, regardless of its status."""
        provider = self.store.get_provider(provider_id)
        spec, root = load_spec(SMOKE_SPEC)
        offers = sorted((g for g in provider.gpu_catalog if g.vram_gb >= spec.gpu.min_vram_gb),
                        key=lambda g: g.usd_per_hour)
        if not offers:
            return False, "provider has no suitable GPU in the registry"
        project = self.store.get_or_create_project("tierhopper-smoke")
        job = Job(project_id=project.id, name=f"smoke-{provider_id}",
                  spec=spec.model_dump() | {"_root": str(root)}, spec_hash=spec.spec_hash())
        package = build_package(root)
        self._save_package(job, package)
        self.store.create_job(job)
        shard = self.store.create_shard(Shard(job_id=job.id))
        attempt = Attempt(shard_id=shard.id, provider_id=provider_id, gpu_type=offers[0].type)
        plan = AttemptPlan(attempt_id=attempt.id, job_id=job.id, spec=spec, package=package, gpu=offers[0],
                           runner_config=self._runner_config(job, shard, attempt, provider, spec),
                           package_url=self._package_url(job))
        try:
            attempt.external_ref = self.adapter(provider).submit(plan)
        except AdapterError as e:
            job.status = JobStatus.FAILED
            self.store.update_job(job)
            return False, str(e)
        self.store.create_attempt(attempt)
        job.status, job.started_at = JobStatus.RUNNING, now()
        self.store.update_job(job)
        on_update(f"submitted to {provider.name} ({offers[0].type}); waiting for the GPU…")
        deadline = time.monotonic() + timeout_s
        last = None
        while time.monotonic() < deadline:
            self._poll_attempt(job, shard, attempt, hop=False)
            if attempt.status != last:
                on_update(f"status: {attempt.status.value}")
                last = attempt.status
            if attempt.status.terminal:
                break
            time.sleep(poll_s)
        if not attempt.status.terminal:  # timed out: never leave a (possibly paid) machine running
            with contextlib.suppress(Exception):
                self.adapter(provider).cancel(attempt.external_ref)
            attempt.status, attempt.end_reason, attempt.ended_at = AttemptStatus.CANCELLED, EndReason.CANCELLED, now()
            self.store.update_attempt(attempt)
            job.status = JobStatus.FAILED
            self.store.update_job(job)
            return False, "smoke test timed out; the machine was stopped"
        if attempt.status != AttemptStatus.SUCCEEDED:
            return False, attempt.message or f"smoke test ended as {attempt.status.value}"
        result = self.results_dir / job.id / "results" / "result.json"
        if not result.is_file():
            # The cloud scheduler may have closed the job first: then the results are in storage, not here yet.
            with contextlib.suppress(Exception):
                self.fetch_results(job.id)
            found = sorted((self.results_dir / job.id).rglob("result.json")) if (
                self.results_dir / job.id).is_dir() else []
            if not found:
                return False, "smoke job finished but result.json is missing"
            result = found[0]
        info = json.loads(result.read_text())
        if not info.get("cuda"):
            return False, "job ran without a GPU"
        return True, f"{info.get('gpu')} · {info.get('vram_gb')} GB · {info.get('tflops')} TFLOPS fp16"

    # ---- helpers -------------------------------------------------------------------------------
    def _event(self, job: Job, type_: str, attempt: Attempt | None = None, **payload: Any) -> None:
        clean = {k: redact(v) if isinstance(v, str) else v for k, v in payload.items()}
        self.store.add_event(Event(job_id=job.id, shard_id=attempt.shard_id if attempt else None,
                                   attempt_id=attempt.id if attempt else None, type=type_, payload=clean))

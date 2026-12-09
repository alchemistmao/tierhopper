"""Domain records shared by the store, scheduler, adapters and MCP server."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator


def now() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return str(uuid.uuid4())


class ProviderStatus(StrEnum):
    PENDING = "pending"
    PENDING_ADAPTER = "pending_adapter"
    ACTIVE = "active"
    UNAVAILABLE = "unavailable"  # connected, but the last health check failed; skipped until it passes again
    DISABLED = "disabled"


class ProviderKind(StrEnum):
    FREE = "free"
    CREDIT_PROGRAM = "credit_program"
    PAID = "paid"


class JobStatus(StrEnum):
    QUEUED = "queued"
    AWAITING_APPROVAL = "awaiting_approval"
    RUNNING = "running"
    PAUSED = "paused"
    NEEDS_ATTENTION = "needs_attention"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AttemptStatus(StrEnum):
    SUBMITTED = "submitted"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    LOST = "lost"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in {AttemptStatus.SUCCEEDED, AttemptStatus.FAILED, AttemptStatus.LOST,
                        AttemptStatus.CANCELLED}


class EndReason(StrEnum):
    COMPLETED = "completed"
    CREDIT_EXHAUSTED = "credit_exhausted"
    SESSION_LIMIT = "session_limit"
    PREEMPTED = "preempted"
    ERROR = "error"
    CANCELLED = "cancelled"


class CreditUnit(StrEnum):
    USD = "usd"
    GPU_HOURS = "gpu_hours"


class CreditSource(StrEnum):
    API = "api"
    ESTIMATE = "estimate"
    MANUAL = "manual"


class GpuOffer(BaseModel):
    type: str
    vram_gb: float
    count: int = 1
    usd_per_hour: float = 0.0  # market (on-demand) price, used for savings and credit estimates


class CreditModel(BaseModel):
    type: str  # monthly_usd | weekly_hours | one_time_usd | pay_as_you_go
    amount: float = 0.0
    resets: str | None = None  # monthly | weekly | None
    reset_weekday: int | None = None  # 0=Mon..6=Sun (weekly)
    notes: str | None = None


class Requirements(BaseModel):
    email: bool = True
    phone: bool = False
    card: bool = False
    notes: str | None = None


class Limits(BaseModel):
    """What a provider can take, as verified facts. Routing reads these and nothing else: a new provider with
    other numbers needs a registry entry, never a change in the logic."""

    # Largest packed job folder that travels inside the request to the provider (0 = never inside the request).
    package_inline_mb: float = 20.0
    # Largest packed job folder its machine downloads from the owner's storage. None = not possible, or not yet
    # seen working with a real run of that size.
    package_fetch_mb: float | None = None
    custom_image: bool = False  # runs the container image a job names in `image:`
    # Free disk a job finds when it starts, as measured on a real run. None = not measured yet: a job that
    # declares `disk_gb` is not sent there.
    disk_free_gb: float | None = None
    # The provider gives each machine the disk we ask for: the job's `disk_gb` plus `disk_base_gb`, the space
    # measured as already taken on its machine when the job starts.
    disk_per_job: bool = False
    disk_base_gb: float = 0.0
    # A machine normally arrives within `start_minutes`; past it the job moves if another place can take it.
    start_minutes: float | None = None
    # Past this without a machine the run is withdrawn and the part goes back to the queue, whatever else.
    start_give_up_minutes: float = 120.0

    def disk_refusal(self, need_gb: float | None) -> str | None:
        """Why a job that needs this much free disk cannot run here, or None if it can."""
        if not need_gb or self.disk_per_job:
            return None
        if self.disk_free_gb is None:
            return f"its free disk has not been measured yet (this job needs {need_gb:g} GB)"
        if self.disk_free_gb < need_gb:
            return f"gives {self.disk_free_gb:g} GB of free disk (this job needs {need_gb:g} GB)"
        return None

    def package_bytes(self, storage: bool) -> int:
        """Largest job folder this provider takes, given whether the owner has storage configured."""
        fetch = (self.package_fetch_mb or 0.0) if storage else 0.0
        return int(max(self.package_inline_mb, fetch) * 2**20)


class Provider(BaseModel):
    id: str
    name: str
    kind: ProviderKind
    status: ProviderStatus = ProviderStatus.PENDING
    adapter: str | None = None
    signup_url: str | None = None
    api_key_url: str | None = None
    login_command: str | None = None
    requirements: Requirements = Field(default_factory=Requirements)
    credit_model: CreditModel
    gpu_catalog: list[GpuOffer] = Field(default_factory=list)
    max_session_hours: float | None = None
    max_concurrent: int | None = None  # simultaneous attempts; static, lives in providers.yaml
    limits: Limits = Field(default_factory=Limits)  # static, lives in providers.yaml
    spend_cap_usd: float = 0.0
    validation_test: str | None = None
    source: str = "seed"
    confidence: float = 1.0
    notes: str | None = None
    # Last login check from each place that starts jobs ("this computer", "cloud"):
    # {place: {"ok": bool, "detail": str, "at": iso}}. Active means every place that checked can use it.
    health: dict[str, Any] = Field(default_factory=dict)
    updated_at: datetime = Field(default_factory=now)

    @field_validator("status", mode="before")
    @classmethod
    def _unknown_status_is_skipped(cls, v):
        # A newer TierHopper may have written a status this version does not know.
        # Skip that provider instead of failing every command that lists providers.
        if isinstance(v, str) and v not in ProviderStatus._value2member_map_:
            return ProviderStatus.DISABLED
        return v


class CreditSnapshot(BaseModel):
    id: str = Field(default_factory=new_id)
    provider_id: str
    measured_at: datetime = Field(default_factory=now)
    remaining: float
    unit: CreditUnit
    source: CreditSource
    expires_at: datetime | None = None


class Project(BaseModel):
    id: str = Field(default_factory=new_id)
    slug: str
    name: str
    created_at: datetime = Field(default_factory=now)


class Job(BaseModel):
    id: str = Field(default_factory=new_id)
    project_id: str
    name: str
    spec: dict[str, Any]
    spec_hash: str
    status: JobStatus = JobStatus.QUEUED
    progress: float = 0.0
    estimate: dict[str, Any] = Field(default_factory=dict)
    results_prefix: str | None = None
    created_at: datetime = Field(default_factory=now)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class Shard(BaseModel):
    id: str = Field(default_factory=new_id)
    job_id: str
    idx: int = 0
    total: int = 1
    items: list[str] = Field(default_factory=list)
    status: JobStatus = JobStatus.QUEUED
    progress: float = 0.0
    checkpoint_key: str | None = None
    checkpoint_at: datetime | None = None


class Attempt(BaseModel):
    id: str = Field(default_factory=new_id)
    shard_id: str
    provider_id: str
    gpu_type: str
    external_ref: dict[str, Any] = Field(default_factory=dict)
    status: AttemptStatus = AttemptStatus.SUBMITTED
    end_reason: EndReason | None = None
    started_at: datetime = Field(default_factory=now)
    ended_at: datetime | None = None
    progress_start: float = 0.0
    progress_end: float | None = None
    gpu_seconds: float = 0.0
    cost_usd: float = 0.0
    market_cost_usd: float = 0.0
    message: str | None = None


class Event(BaseModel):
    id: str = Field(default_factory=new_id)
    job_id: str
    shard_id: str | None = None
    attempt_id: str | None = None
    ts: datetime = Field(default_factory=now)
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)

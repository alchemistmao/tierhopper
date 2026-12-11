"""Job specification (`tierhopper.yaml`) parsing and validation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SPEC_FILENAME = "tierhopper.yaml"
SECRET_NAME = r"[A-Z][A-Z0-9_]{0,63}"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GpuRequirement(_Strict):
    min_vram_gb: float = Field(default=0, ge=0)
    types: list[str] = Field(default_factory=list)
    count: int = Field(default=1, ge=1, le=8)


class CheckpointConfig(_Strict):
    dir: str = "checkpoints/"
    every_minutes: int = Field(default=10, ge=1, le=240)


class ShardConfig(_Strict):
    over: str | None = None
    count: int | None = Field(default=None, ge=1, le=256)
    max_parallel: int = Field(default=4, ge=1, le=64)

    @model_validator(mode="after")
    def _one_source(self) -> ShardConfig:
        if (self.over is None) == (self.count is None):
            raise ValueError("shard needs exactly one of `over` or `count`")
        return self


class ServeConfig(_Strict):
    engine: str = "vllm"
    model: str
    args: list[str] = Field(default_factory=list)

    @field_validator("engine")
    @classmethod
    def _known_engine(cls, v: str) -> str:
        if v != "vllm":
            raise ValueError("only `vllm` is supported")
        return v


class ProgressConfig(_Strict):
    """The job reports its progress through `tierhopper_job`; `unit` is the word for what it counts."""
    unit: str = Field(pattern=r"^[a-z][a-z ]{0,23}$")


DOCKER_UNSUPPORTED = (
    "this job declares `docker: true` (it runs Docker inside the machine), and no provider TierHopper uses can "
    "do that yet: the machines of Vast.ai, RunPod, Lightning, Modal and Kaggle are themselves containers, with "
    "no Docker daemon inside. Nothing was started and nothing was spent.")

PROGRESS_MISSING = (
    "tierhopper.yaml must say how the job reports progress. Add one of:\n"
    "  progress: {unit: prompts}   # the job reports; `unit` is what it counts (pages, prompts, steps...)\n"
    "  progress: none              # the job does not report (it is shown only as running)\n"
    "A job that reports calls `from tierhopper_job import Progress` (TierHopper puts that file in the job):\n"
    "  bar = Progress(total=<units in the WHOLE job, every stage added up>)\n"
    "  for chunk in bar.chunks(items, 32): ...   # or bar.add(n) after each piece of work")
PROGRESS_NOT_CALLED = (
    "tierhopper.yaml declares `progress: {unit: %s}` but no file of the job reports it. In the script:\n"
    "  from tierhopper_job import Progress\n"
    "  bar = Progress(total=<units in the WHOLE job, every stage added up>)\n"
    "  for chunk in bar.chunks(items, 32): ...   # or bar.add(n) after each piece of work\n"
    "(a script in another language prints the line `TIERHOPPER_PROGRESS <done> <total>` itself). "
    "If the job really cannot report, declare `progress: none`.")


class JobSpec(_Strict):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$")
    project: str = Field(default="default", pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$")
    entrypoint: str = Field(min_length=1)
    workdir: str = "."
    python: str = "3.11"
    requirements: str | None = None
    apt: list[str] = Field(default_factory=list)  # extra system packages (git, curl, wget are always there)
    gpu: GpuRequirement = Field(default_factory=GpuRequirement)
    estimate_hours: float | None = Field(default=None, gt=0)
    # Free disk the job needs for everything it downloads and writes (model weights, merged models, datasets,
    # results). Declared: the job only goes where that much is free. Not declared: nothing is promised.
    disk_gb: float | None = Field(default=None, gt=0, le=1000)
    timeout_minutes: int = Field(default=60, ge=1, le=24 * 60)
    checkpoint: CheckpointConfig | None = None
    progress_file: str | None = None
    # How the job reports progress: {unit: ...} or "none". Required when a job is sent (None only on jobs
    # stored before the rule existed).
    progress: ProgressConfig | Literal["none"] | None = None
    shard: ShardConfig | None = None
    serve: ServeConfig | None = None
    outputs: list[str] = Field(default_factory=list)
    # A ready container image from a public registry (e.g. "pytorch/pytorch:2.8.0-cuda12.8-cudnn9-runtime").
    # It must have Python with pip. Without it, each provider uses its own default environment.
    image: str | None = Field(default=None, max_length=255,
                              pattern=r"^[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9._-]+)?(@sha256:[a-f0-9]{64})?$")
    cuda_compiler: bool = False  # full CUDA toolkit (nvcc) for code that compiles GPU kernels at run time
    allow_paid: bool = False
    # Names of secrets the job reads as environment variables (e.g. HF_TOKEN). Only the names live here: the
    # values are saved once with `tierhopper secret set NAME` and handed to the job's machine at start.
    secrets: list[str] = Field(default_factory=list, max_length=16)
    # The job runs Docker itself (docker build / docker run inside the machine). No provider offers that yet, so
    # such a job is refused when sent instead of failing on a paid machine.
    docker: bool = False

    @field_validator("secrets")
    @classmethod
    def _secret_names(cls, v: list[str]) -> list[str]:
        import re

        for name in v:
            if not re.fullmatch(SECRET_NAME, name):
                raise ValueError(f"invalid secret name: {name!r} (use capitals, digits and _, like HF_TOKEN)")
            if name.startswith("TH_") or name.startswith("TIERHOPPER_"):
                raise ValueError(f"secret name {name!r} is reserved for TierHopper itself")
        if len(set(v)) != len(v):
            raise ValueError("a secret is listed twice")
        return v

    @field_validator("apt")
    @classmethod
    def _package_names(cls, v: list[str]) -> list[str]:
        import re

        for name in v:
            if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]{0,63}", name):
                raise ValueError(f"invalid apt package name: {name!r}")
        return v

    def spec_hash(self) -> str:
        """Stable hash of the fields that affect runtime (used for history-based estimates)."""
        relevant = self.model_dump(exclude={"name", "estimate_hours", "allow_paid", "progress", "disk_gb",
                                            "secrets", "docker"})
        if relevant.get("image") is None:
            relevant.pop("image")  # jobs written before `image:` existed keep their hash, and their history
        raw = json.dumps(relevant, sort_keys=True).encode()
        return hashlib.sha256(raw).hexdigest()[:16]


class SpecError(ValueError):
    pass


def load_spec(path: str | Path) -> tuple[JobSpec, Path]:
    """Load a spec from a file or a directory containing `tierhopper.yaml`.

    Returns the spec and the resolved job root directory (spec dir + `workdir`).
    """
    p = Path(path).expanduser().resolve()
    if p.is_dir():
        p = p / SPEC_FILENAME
    if not p.is_file():
        raise SpecError(f"spec not found: {p}")
    try:
        data = yaml.safe_load(p.read_text()) or {}
    except yaml.YAMLError as e:
        raise SpecError(f"invalid YAML in {p}: {e}") from e
    spec = parse_spec(data)
    root = (p.parent / spec.workdir).resolve()
    if not root.is_dir():
        raise SpecError(f"workdir does not exist: {root}")
    if spec.requirements and not (root / spec.requirements).is_file():
        raise SpecError(f"requirements file not found: {root / spec.requirements}")
    return spec, root


def parse_spec(data: dict) -> JobSpec:
    try:
        return JobSpec.model_validate(data)
    except ValueError as e:
        raise SpecError(str(e)) from e

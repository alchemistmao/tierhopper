"""Provider adapter interface and shared helpers."""

from __future__ import annotations

import io
import json
import shlex
import tarfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from tierhopper.models import AttemptStatus, CreditSource, CreditUnit, GpuOffer, Provider
from tierhopper.spec import JobSpec

# Never shipped to a provider, on top of .gitignore-style defaults.
DEFAULT_EXCLUDES = {".git", ".venv", "venv", "__pycache__", "node_modules", ".env", "checkpoints", "results",
                    ".tierhopper", ".DS_Store", "kaggle.json", ".modal.toml"}
# A job folder travels in one of two ways:
#  - inside the request to the provider, up to that provider's `limits.package_inline_mb`;
#  - or, with storage configured (R2), it is uploaded once and the provider's machine downloads it by a
#    private, short-lived address, up to its `limits.package_fetch_mb`. A hop needs no second upload.
# The numbers live in providers.yaml, per provider. This default only sizes the built-in smoke test.
INLINE_PACKAGE_BYTES = 20 * 2**20


class AdapterError(RuntimeError):
    pass


@dataclass
class ValidationResult:
    ok: bool
    detail: str


@dataclass
class CreditReading:
    remaining: float
    unit: CreditUnit
    source: CreditSource
    total: float | None = None
    resets_at: datetime | None = None


RUNNER_FILE = "_tierhopper_runner.py"
HELPER_FILE = "tierhopper_job.py"  # progress reporting, importable by the job's own code
HELPER_SOURCE = Path(__file__).resolve().parents[1] / "job_helper.py"
RUNNER_SOURCE = Path(__file__).resolve().parents[1] / "runner_script.py"


@dataclass
class AttemptPlan:
    attempt_id: str
    job_id: str
    spec: JobSpec
    package: bytes  # tar.gz of the job dir + the runner (see build_package)
    gpu: GpuOffer
    runner_config: dict[str, Any] = field(default_factory=dict)
    package_url: str | None = None  # presigned GET of the package in R2 (providers that download it)
    inline_limit: int = INLINE_PACKAGE_BYTES  # the provider's `limits.package_inline_mb`, in bytes

    def inline(self) -> bool:
        """True when the package goes inside the request; False when the machine must download it."""
        if len(self.package) <= self.inline_limit:
            return True
        if not self.package_url:
            raise AdapterError(f"job folder is {len(self.package) / 2**20:.1f} MB packed; this provider takes "
                               f"{self.inline_limit / 2**20:g} MB inside its request and there is no storage to "
                               "fetch it from (tierhopper config r2)")
        return False
    gpu_fallbacks: list[str] = field(default_factory=list)  # slower GPU types to accept if `gpu` has no capacity
    # The job's secrets (name -> value), set as environment variables for the job only. Never printed or stored.
    secrets: dict[str, str] = field(default_factory=dict, repr=False)

    def secrets_env(self) -> dict[str, str]:
        """What a provider puts in the machine's environment for the secrets: one JSON variable the runner unpacks
        for the job (and masks in every line the job prints)."""
        return {"TH_SECRETS": json.dumps(self.secrets)} if self.secrets else {}

    @property
    def requirements(self) -> str | None:
        return read_member(self.package, self.spec.requirements) if self.spec.requirements else None

    @property
    def command(self) -> str:
        return f"python {RUNNER_FILE}"


@dataclass
class AttemptState:
    status: AttemptStatus
    message: str | None = None
    gpu_seconds: float | None = None
    result: dict[str, Any] | None = None
    billed_usd: float | None = None  # what the provider says this attempt cost (credit or money)


class ProviderAdapter(Protocol):
    id: str

    def validate_credentials(self) -> ValidationResult: ...
    def credit_remaining(self, provider: Provider) -> CreditReading: ...
    def submit(self, plan: AttemptPlan) -> dict[str, Any]: ...
    def poll(self, ref: dict[str, Any]) -> AttemptState: ...
    def fetch_outputs(self, ref: dict[str, Any], dest: Path) -> list[Path]: ...
    def cancel(self, ref: dict[str, Any]) -> None: ...
    def max_session(self, provider: Provider) -> timedelta | None: ...


# Packages the provider's own image ships too old for today's libraries, upgraded after the job's requirements.
# brotli: huggingface_hub downloads through httpx2, which calls brotli with an argument only brotli 1.2+ has
# (older images fail every model download with "process() takes no keyword arguments").
ENV_FIXES = ["brotli>=1.2"]


def pip_step(requirements: str | None) -> str:
    """Shell step that installs the job's requirements, then ENV_FIXES (so they are not downgraded again)."""
    fixes = "pip install -q -U " + " ".join(f"'{p}'" for p in ENV_FIXES)
    return f"pip install -q -r {shlex.quote(requirements)} && {fixes}" if requirements else fixes


def apt_step(packages: list[str]) -> str | None:
    """Shell step that installs the job's `apt:` packages (names are validated by the spec). Every provider
    must run it: a job that asks for a system tool cannot find it missing on the next provider it hops to."""
    if not packages:
        return None
    return ("(apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
            f"--no-install-recommends {' '.join(packages)} >/dev/null)")


def pack_workdir(root: Path, extra_excludes: set[str] | None = None,
                 limit: int = INLINE_PACKAGE_BYTES) -> bytes:
    """Tar+gzip the job directory, skipping secrets, VCS and artefact folders."""
    excludes = DEFAULT_EXCLUDES | (extra_excludes or set())
    ignore_file = root / ".tierhopperignore"
    if ignore_file.is_file():
        excludes |= {line.strip().rstrip("/") for line in ignore_file.read_text().splitlines()
                     if line.strip() and not line.startswith("#")}

    def _filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = Path(info.name).parts
        if any(p in excludes or p.startswith(".env") for p in parts):
            return None
        return info

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for child in sorted(root.iterdir()):
            tar.add(child, arcname=child.name, filter=_filter)
    data = buf.getvalue()
    if len(data) > limit:
        raise AdapterError(f"job package is {len(data) // 2**20} MB; limit is {limit // 2**20} MB "
                           "(let the script download data and models, or add a .tierhopperignore)")
    return data


def build_package(root: Path, limit: int = INLINE_PACKAGE_BYTES) -> bytes:
    """Job package: the job directory plus the TierHopper runner at the top level."""
    base = pack_workdir(root, limit=limit)
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(base), mode="r:gz") as src, tarfile.open(fileobj=buf, mode="w:gz") as dst:
        for member in src.getmembers():
            if member.name == HELPER_FILE:
                continue  # a copy kept in the folder for local runs: the current one is shipped instead
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)
        dst.add(RUNNER_SOURCE, arcname=RUNNER_FILE)
        dst.add(HELPER_SOURCE, arcname=HELPER_FILE)
    return buf.getvalue()


def reports_progress(package: bytes) -> bool:
    """Does any file the job ships use the progress helper, or print the progress line itself? An exact text
    search over the job's own files (the two files TierHopper adds are not counted)."""
    words = (b"tierhopper_job", b"TIERHOPPER_PROGRESS")
    with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile() or member.name in (RUNNER_FILE, HELPER_FILE) or member.size > 5 * 2**20:
                continue
            data = tar.extractfile(member).read()
            if any(w in data for w in words):
                return True
    return False


def read_member(package: bytes, name: str) -> str | None:
    with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as tar:
        try:
            f = tar.extractfile(name)
        except KeyError:
            return None
        return f.read().decode() if f else None


def extract_tar(data: bytes, dest: Path) -> list[Path]:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")
        return [dest / m.name for m in tar.getmembers() if m.isfile()]

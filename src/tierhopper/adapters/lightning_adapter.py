"""Lightning AI adapter (lightning_sdk Jobs, image mode).

The job runs a public PyTorch image; its command downloads the job package from R2 through a
presigned URL, installs requirements and starts the TierHopper runner. Requires R2.
Credentials: `lightning login` (official, ~/.lightning/credentials.json) on the Mac; the control plane
gets LIGHTNING_USER_ID / LIGHTNING_API_KEY copied into the Keychain and the cloud service's variables at connect time.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
from datetime import timedelta
from pathlib import Path
from typing import Any

from tierhopper import credentials
from tierhopper.adapters.base import (
    RUNNER_FILE,
    AdapterError,
    AttemptPlan,
    AttemptState,
    CreditReading,
    ValidationResult,
    apt_step,
)
from tierhopper.models import AttemptStatus, CreditSource, CreditUnit, Provider
from tierhopper.redact import redact

IMAGE = "pytorch/pytorch:2.8.0-cuda12.8-cudnn9-runtime"
# Slim images ship without git/curl and without a C compiler. Jobs need the first to fetch code or weights and
# the second whenever PyTorch compiles a model (vLLM failed with "Failed to find C compiler", 2026-12-08).
SYSTEM_TOOLS = ("(command -v git >/dev/null && command -v curl >/dev/null && command -v gcc >/dev/null) || "
                "(apt-get update -qq && apt-get install -y -qq git curl wget gcc g++ >/dev/null)")
MACHINES = {"T4": "T4", "L4": "L4", "L40S": "L40S", "A100-40GB": "A100_40GB", "A100-80GB": "A100_80GB",
            "H100": "H100"}
_STATUS = {
    "NotCreated": AttemptStatus.SUBMITTED,
    "Pending": AttemptStatus.QUEUED,
    "Running": AttemptStatus.RUNNING,
    "Stopping": AttemptStatus.RUNNING,
    "Completed": AttemptStatus.SUCCEEDED,
    "Failed": AttemptStatus.FAILED,
    "Stopped": AttemptStatus.CANCELLED,
}


def _auth() -> None:
    """Prefer the browser login of this machine; where there is none (the cloud scheduler), use the
    organization's service-account key kept in the Keychain / the cloud service's variables."""
    if logged_in() and not os.environ.get("LIGHTNING_API_KEY"):
        return
    api_key = credentials.get_secret("lightning", "service_key")
    if api_key:
        os.environ["LIGHTNING_API_KEY"] = api_key


def logged_in() -> bool:
    """`lightning login` was done on this machine (login.json since SDK 2026.11, credentials.json before)."""
    home = Path.home() / ".lightning"
    return (home / "login.json").is_file() or (home / "credentials.json").is_file()


def _teamspace() -> str:
    ts = credentials.get_secret("lightning", "teamspace")
    if not ts:
        raise AdapterError("Lightning teamspace unknown; run `tierhopper connect lightning`")
    return ts


def _account() -> tuple[str, str]:
    """(owner/teamspace, teamspace id) of the logged-in account, read from the account itself.

    A teamspace belongs either to the user or to an organization (Lightning moves personal accounts into
    one), so the owner is read from the membership and never assumed to be the user."""
    _auth()
    from lightning_sdk.lightning_cloud.rest_client import LightningClient

    client = LightningClient(max_tries=2)
    spaces = client.projects_service_list_memberships().memberships or []
    if not spaces:
        raise AdapterError("no Lightning teamspace found for this account")
    space = next((m for m in spaces if m.is_default), spaces[0])
    if str(space.owner_type).lower().endswith("organization"):
        owner = None
        with contextlib.suppress(Exception):
            orgs = client.organizations_service_list_organizations().organizations or []
            owner = next((o.name for o in orgs if o.id == space.owner_id), None)
        if owner is None:  # a service-account key scoped to the teamspace cannot list organizations
            with contextlib.suppress(Exception):
                owner = client.organizations_service_get_organization(space.owner_id).name
        if owner is None:  # the name this machine's own login already found for the same teamspace
            known = credentials.get_secret("lightning", "teamspace") or ""
            owner = known.split("/")[0] if known.endswith(f"/{space.name}") else None
        if owner is None:
            raise AdapterError("the Lightning teamspace belongs to an organization this login cannot see")
    else:
        owner = client.auth_service_get_user().username
    return f"{owner}/{space.name}", space.project_id


def discover_teamspace() -> str:
    """owner/teamspace of the logged-in account."""
    return _account()[0]


def import_login_credentials() -> bool:
    """True when this machine is logged in. An old-style login file also carries a key the control plane can
    use: copy it to the Keychain. The browser login (SDK 2026.11+) has no such key, so the cloud scheduler
    follows Lightning jobs through the runner's own reports and this machine does the asking."""
    creds_file = Path.home() / ".lightning" / "credentials.json"
    if creds_file.is_file():
        data = json.loads(creds_file.read_text())
        if data.get("user_id") and data.get("api_key"):
            credentials.set_secret("lightning", "user_id", data["user_id"])
            credentials.set_secret("lightning", "api_key", data["api_key"])
    return logged_in()


class LightningAdapter:
    id = "lightning"

    def validate_credentials(self) -> ValidationResult:
        try:
            teamspace, _ = _account()
        except Exception as e:  # noqa: BLE001
            return ValidationResult(False, redact(f"Lightning auth failed: {e}"))
        if credentials.get_secret("lightning", "teamspace") != teamspace:
            credentials.set_secret("lightning", "teamspace", teamspace)  # the account moved (e.g. into an org)
        return ValidationResult(True, f"Lightning login valid · teamspace {teamspace}")

    def credit_remaining(self, provider: Provider, used_usd: float = 0.0) -> CreditReading:
        total = provider.credit_model.amount
        try:  # the balance Lightning itself shows for the teamspace
            from lightning_sdk.lightning_cloud.rest_client import LightningClient

            balance = LightningClient(max_tries=2).billing_service_get_project_balance(_account()[1]).balance
            return CreditReading(float(balance), CreditUnit.USD, CreditSource.API, total=total)
        except Exception:  # noqa: BLE001 - no login on this machine (cloud scheduler) or Lightning not answering
            return CreditReading(max(total - used_usd, 0.0), CreditUnit.USD, CreditSource.ESTIMATE, total=total)

    def submit(self, plan: AttemptPlan) -> dict[str, Any]:
        if not plan.package_url:
            raise AdapterError("Lightning needs R2 (the job downloads its package by URL)")
        wanted = [g for g in (plan.gpu.type, *plan.gpu_fallbacks) if g in MACHINES]
        if not wanted:
            raise AdapterError(f"unsupported Lightning GPU: {plan.gpu.type}")
        _auth()
        from lightning_sdk import Job, Machine

        name = f"th-{plan.attempt_id[:8]}"
        fetch = ("import urllib.request,sys; urllib.request.urlretrieve(sys.argv[1], '/tmp/pkg.tgz')")
        steps = [
            SYSTEM_TOOLS,
            f"python -c {shlex.quote(fetch)} \"$TH_PACKAGE_URL\"",
            "mkdir -p /job && tar xzf /tmp/pkg.tgz -C /job && cd /job",
        ]
        if apt_step(plan.spec.apt):
            steps.append(apt_step(plan.spec.apt))
        if plan.spec.requirements:
            steps.append(f"pip install -q -r {shlex.quote(plan.spec.requirements)}")
        steps.append(f"python {RUNNER_FILE}")
        env = {"TH_PACKAGE_URL": plan.package_url, "TH_RUNNER_CONFIG": json.dumps(plan.runner_config)}
        # Lightning refuses (403) a machine the account's plan may not start, while smaller ones are allowed
        # (seen 2026-12-08: L40S refused, T4 ran minutes later). So a refused machine means "try the next one".
        refused: list[str] = []
        for gpu in wanted:
            try:
                job = Job.run(name=name, machine=getattr(Machine, MACHINES[gpu]), image=IMAGE,
                              command=" && ".join(steps), teamspace=_teamspace(), env=env, tags=["tierhopper"])
            except Exception as e:  # noqa: BLE001
                said = str(getattr(e, "body", "") or "")[:300]  # Lightning's own words for the refusal
                error = redact(f"Lightning submit failed: {e}{' · ' + said if said else ''}")
                if getattr(e, "status", None) == 403 or "response: 403" in str(e):
                    refused.append(f"{gpu}: {error}")
                    continue
                raise AdapterError(error) from e
            return {"job": name, "teamspace": _teamspace(), "url": getattr(job, "link", None), "gpu": gpu,
                    "refused": [r[:200] for r in refused]}
        raise AdapterError("Lightning refused every GPU that fits this job · " + " | ".join(refused))

    def _job(self, ref: dict[str, Any]):
        _auth()
        from lightning_sdk import Job

        return Job(ref["job"], teamspace=ref["teamspace"])

    def poll(self, ref: dict[str, Any]) -> AttemptState:
        try:
            job = self._job(ref)
        except ValueError:
            return AttemptState(AttemptStatus.LOST, message="job no longer exists on Lightning")
        raw = getattr(job.status, "value", str(job.status))
        status = _STATUS.get(raw, AttemptStatus.RUNNING)
        seconds = None
        if status.terminal and job.started_at and job.stopped_at:
            seconds = (job.stopped_at - job.started_at).total_seconds()
        message = None
        if status == AttemptStatus.FAILED:
            try:
                logs = job.logs(tail=40)
                text = logs if isinstance(logs, str) else "\n".join(str(line) for line in logs)
                message = redact(text)[-2000:]
            except Exception:  # noqa: BLE001
                message = "failed (logs unavailable)"
        billed = None
        if status.terminal:
            with contextlib.suppress(Exception):
                billed = float(job.total_cost) if job.total_cost is not None else None
        return AttemptState(status, message=message, gpu_seconds=seconds, billed_usd=billed)

    def fetch_outputs(self, ref: dict[str, Any], dest: Path, result: dict | None = None) -> list[Path]:
        return []  # outputs always travel through R2 for Lightning

    def cancel(self, ref: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            self._job(ref).stop()

    def max_session(self, provider: Provider) -> timedelta | None:
        return timedelta(hours=provider.max_session_hours) if provider.max_session_hours else None

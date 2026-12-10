"""Baseten adapter: one-time free credit for new workspaces, spent on Training jobs (NVIDIA GPUs).

A Training job runs a public image and a shell command (docs.baseten.co/reference/training-api). As on
RunPod, the command downloads the job package from R2 through a presigned URL and runs the TierHopper
runner; the job ends when the command ends. Outputs travel through R2.

Baseten has no endpoint for the remaining credit. What it does report is how much credit each period
used (billing usage summary), so the balance is the grant (credit_model.amount) minus what Baseten says
was used. Baseten never stops a training job when credit runs out (its budgets do not cover training):
the runner's own time limit and the credit check before each attempt are what keep it inside the grant.
"""

from __future__ import annotations

import json
import shlex
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, timedelta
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
from tierhopper.adapters.lightning_adapter import SYSTEM_TOOLS
from tierhopper.adapters.runpod_adapter import IMAGE
from tierhopper.models import AttemptStatus, CreditSource, CreditUnit, Provider
from tierhopper.redact import redact

API = "https://api.baseten.co/v1"
PROJECT = "tierhopper"
# TierHopper GPU names -> Baseten training accelerators (docs.baseten.co/training/concepts/basics).
GPUS = {"T4": "T4", "L4": "L4", "A10G": "A10G", "A100-80GB": "A100", "H100": "H100", "H200": "H200"}
USAGE_FROM = date(2026, 1, 1)  # the usage summary has data from this day on
STATUS = {
    "TRAINING_JOB_PENDING": AttemptStatus.QUEUED,
    "TRAINING_JOB_CREATED": AttemptStatus.QUEUED,
    "TRAINING_JOB_DEPLOYING": AttemptStatus.QUEUED,
    "TRAINING_JOB_RUNNING": AttemptStatus.RUNNING,
    "TRAINING_JOB_COMPLETED": AttemptStatus.SUCCEEDED,
    "TRAINING_JOB_FAILED": AttemptStatus.FAILED,
    "TRAINING_JOB_DEPLOY_FAILED": AttemptStatus.FAILED,
    "TRAINING_JOB_STOPPED": AttemptStatus.CANCELLED,
    "TRAINING_JOB_PREEMPTED": AttemptStatus.LOST,  # Baseten does not retry: TierHopper resumes it
}


def _key() -> str:
    key = credentials.get_secret("baseten", "api_key")
    if not key:
        raise AdapterError("Baseten API key missing; run `tierhopper connect baseten`")
    return key


def _call(method: str, path: str, body: dict | None = None, query: dict | None = None) -> Any:
    url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {_key()}", "Content-Type": "application/json",
                                          "Accept": "application/json",
                                          "User-Agent": "tierhopper/0.1 (+https://github.com/alchemistmao/tierhopper)"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise AdapterError(redact(f"Baseten {method} {path} failed: HTTP {e.code} {e.read()[:300]!r}")) from e
    return json.loads(raw) if raw else None


def credit_used(today: date | None = None) -> float:
    """Credit Baseten says this workspace used, all products, since its usage data starts (31-day windows)."""
    today = today or datetime.now(UTC).date()
    used, start = 0.0, USAGE_FROM
    while start <= today:
        end = min(start + timedelta(days=30), today)
        data = _call("GET", "/billing/usage_summary", query={"start_date": start.isoformat(),
                                                              "end_date": end.isoformat()}) or {}
        for part in data.values():
            if isinstance(part, dict):
                used += float(part.get("credits_used") or 0)
        start = end + timedelta(days=1)
    return used


def start_script(plan: AttemptPlan) -> str:
    fetch = "import urllib.request,sys; urllib.request.urlretrieve(sys.argv[1], '/tmp/pkg.tgz')"
    steps = [SYSTEM_TOOLS, f"python -c {shlex.quote(fetch)} \"$TH_PACKAGE_URL\"",
             "mkdir -p /job && tar xzf /tmp/pkg.tgz -C /job && cd /job"]
    if apt_step(plan.spec.apt):
        steps.append(apt_step(plan.spec.apt))
    if plan.spec.requirements:
        steps.append(f"pip install -q -r {shlex.quote(plan.spec.requirements)}")
    steps.append(f"python {RUNNER_FILE}")
    return " && ".join(steps)


class BasetenAdapter:
    id = "baseten"
    terminates_on_exit = True  # a training job ends when its command ends

    def validate_credentials(self) -> ValidationResult:
        try:
            _call("GET", "/training_projects")
        except Exception as e:  # noqa: BLE001
            return ValidationResult(False, redact(f"Baseten did not accept the key for training jobs: {e}"))
        try:
            used = credit_used()
        except Exception as e:  # noqa: BLE001
            return ValidationResult(False, redact(f"Baseten key works, but its billing usage did not answer: {e}"))
        return ValidationResult(True, f"Baseten key valid · credit used so far ${used:.2f}")

    def credit_remaining(self, provider: Provider, used_usd: float = 0.0) -> CreditReading:
        total = provider.credit_model.amount
        try:
            return CreditReading(max(total - credit_used(), 0.0), CreditUnit.USD, CreditSource.API, total=total)
        except Exception:  # noqa: BLE001
            return CreditReading(max(total - used_usd, 0.0), CreditUnit.USD, CreditSource.ESTIMATE, total=total)

    def submit(self, plan: AttemptPlan) -> dict[str, Any]:
        if not plan.package_url:
            raise AdapterError("Baseten needs R2 (the job downloads its package by URL)")
        accel = GPUS.get(plan.gpu.type)
        if accel is None:
            raise AdapterError(f"unsupported Baseten GPU: {plan.gpu.type}")
        project = _call("POST", "/training_projects",
                        {"training_project": {"name": PROJECT, "project_accelerator": accel}})
        pid = project["training_project"]["id"]
        body = {"training_job": {
            "name": f"th-{plan.attempt_id[:8]}",
            "image": {"base_image": IMAGE},
            "compute": {"node_count": 1, "accelerator": {"accelerator": accel, "count": plan.spec.gpu.count}},
            "runtime": {"start_commands": [f"bash -c {shlex.quote(start_script(plan))}"],
                        "environment_variables": {"TH_PACKAGE_URL": plan.package_url,
                                                  "TH_RUNNER_CONFIG": json.dumps(plan.runner_config)}},
        }}
        job = _call("POST", f"/training_projects/{pid}/jobs", body)
        return {"project_id": pid, "job_id": job["training_job"]["id"]}

    def poll(self, ref: dict[str, Any]) -> AttemptState:
        try:
            got = _call("GET", f"/training_projects/{ref['project_id']}/jobs/{ref['job_id']}")
        except AdapterError as e:
            if "HTTP 404" in str(e):
                return AttemptState(AttemptStatus.LOST, message="training job no longer exists")
            raise
        job = (got or {}).get("training_job", {})
        status = STATUS.get(job.get("current_status", ""), AttemptStatus.RUNNING)
        message = job.get("error_message") or None
        return AttemptState(status, message=redact(message) if message else None)

    def fetch_outputs(self, ref: dict[str, Any], dest: Path, result: dict | None = None) -> list[Path]:
        return []  # outputs always travel through R2

    def cancel(self, ref: dict[str, Any]) -> None:
        try:
            _call("POST", f"/training_projects/{ref['project_id']}/jobs/{ref['job_id']}/stop", {})
        except AdapterError as e:
            if "HTTP 404" not in str(e):
                raise

    def max_session(self, provider: Provider) -> timedelta | None:
        return None

"""Vast.ai adapter (paid, low cost, only after explicit approval).

Vast.ai is a marketplace: each job rents the cheapest verified, reliable on-demand machine that has the
GPU, and never one priced above the catalog price plus COST_MARGIN (prices move; the approval was given
for the catalog price). The machine runs a public PyTorch image; its start command downloads the job
package from R2 through a presigned URL and runs the TierHopper runner, then idles. The scheduler then
DESTROYS the instance (never just stops it): Vast bills the disk for as long as the instance exists.
Interruptible (bid) machines are never used: they can be paused at any moment.
"""

from __future__ import annotations

import base64
import json
import shlex
import urllib.error
import urllib.request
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
    pip_step,
)
from tierhopper.adapters.lightning_adapter import SYSTEM_TOOLS
from tierhopper.adapters.runpod_adapter import disk_gb
from tierhopper.models import AttemptStatus, CreditSource, CreditUnit, Provider
from tierhopper.redact import redact
from tierhopper.routing import COST_MARGIN

API = "https://console.vast.ai/api/v0"
LIST_API = "https://console.vast.ai/api/v1/instances/"  # the v0 list answers 410 deprecated (2026-12-10)
IMAGE = "pytorch/pytorch:2.8.0-cuda12.8-cudnn9-devel"
MIN_CUDA = 12.8  # the image's CUDA: the host driver must support it
MIN_RELIABILITY = 0.98
OFFERS_TRIED = 3  # an offer can be taken by someone else between the search and the rental
# Our GPU names → Vast's names (as its search returns them) and the least VRAM in MB that tells variants apart.
GPUS = {"L4": (["L4"], 0), "RTX-4090": (["RTX 4090"], 0), "A40": (["A40"], 0),
        "L40S": (["L40S"], 0), "A100-80GB": (["A100 PCIE", "A100 SXM4"], 79000),
        "H100": (["H100 SXM", "H100 PCIE"], 79000)}


def _key() -> str:
    key = credentials.get_secret("vast", "api_key")
    if not key:
        raise AdapterError("Vast.ai API key missing; run `tierhopper connect vast`")
    return key


def _call(method: str, path: str, body: dict | None = None) -> Any:
    req = urllib.request.Request(path if path.startswith("https://") else f"{API}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {_key()}", "Content-Type": "application/json",
                                          "User-Agent": "tierhopper/0.1 (+https://github.com/alchemistmao/tierhopper)",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise AdapterError(redact(f"Vast.ai {method} failed: HTTP {e.code} {e.read()[:300]!r}")) from e
    return json.loads(raw) if raw else None


MAX_LOOKUP_USD = 100.0  # no real limit: only to look prices up, never to rent


def offers(gpu_type: str, count: int, disk: int, max_usd_per_hour: float) -> list[dict]:
    """The cheapest on-demand offers for the GPU, never above the price the owner approved."""
    names, min_ram = GPUS[gpu_type]
    query = {"gpu_name": {"in": names}, "num_gpus": {"eq": count}, "rentable": {"eq": True},
             "verified": {"eq": True}, "reliability": {"gte": MIN_RELIABILITY}, "cuda_max_good": {"gte": MIN_CUDA},
             "disk_space": {"gte": disk}, "dph_total": {"lte": max_usd_per_hour}, "type": "ondemand",
             "order": [["dph_total", "asc"]], "limit": OFFERS_TRIED}
    if min_ram:
        query["gpu_ram"] = {"gte": min_ram}
    found = (_call("POST", "/bundles/", query) or {}).get("offers") or []
    return [o for o in (found if isinstance(found, list) else [found]) if o.get("dph_total", 1e9) <= max_usd_per_hour]


def _env(plan: AttemptPlan) -> str:
    """Docker-style env flags. The values are base64, so no URL or JSON character can break the string."""
    def b64(text: str) -> str:
        return base64.b64encode(text.encode()).decode()

    flags = (f"-e TH_PACKAGE_URL_B64={b64(plan.package_url or '')} "
             f"-e TH_RUNNER_CONFIG_B64={b64(json.dumps(plan.runner_config))}")
    secrets = plan.secrets_env().get("TH_SECRETS")
    return f"{flags} -e TH_SECRETS_B64={b64(secrets)}" if secrets else flags


def start_script(plan: AttemptPlan) -> str:
    fetch = "import urllib.request,sys; urllib.request.urlretrieve(sys.argv[1], '/tmp/pkg.tgz')"
    steps = ['export TH_RUNNER_CONFIG="$(echo "$TH_RUNNER_CONFIG_B64" | base64 -d)"',
             'export TH_PACKAGE_URL="$(echo "$TH_PACKAGE_URL_B64" | base64 -d)"', SYSTEM_TOOLS,
             f"python -c {shlex.quote(fetch)} \"$TH_PACKAGE_URL\"",
             "mkdir -p /job && tar xzf /tmp/pkg.tgz -C /job && cd /job"]
    if apt_step(plan.spec.apt):
        steps.append(apt_step(plan.spec.apt))
    steps.append(pip_step(plan.spec.requirements))
    steps.append(f"python {RUNNER_FILE}")
    return " && ".join(steps) + "; echo '[tierhopper] runner finished'; sleep infinity"


class VastAdapter:
    id = "vast"
    terminates_on_exit = False  # the machine idles after the runner exits; the scheduler destroys it

    def validate_credentials(self) -> ValidationResult:
        try:
            balance = self._balance()
        except Exception as e:  # noqa: BLE001
            return ValidationResult(False, redact(f"Vast.ai auth failed: {e}"))
        try:  # jobs are started through the instances API, which must answer too
            _call("GET", LIST_API)
        except Exception as e:  # noqa: BLE001
            return ValidationResult(False, redact(f"Vast.ai cannot start machines (instances API: {e})"))
        return ValidationResult(True, f"Vast.ai key valid · balance ${balance:.2f}")

    def _balance(self) -> float:
        me = _call("GET", "/users/current/") or {}
        value = me.get("credit", me.get("balance"))
        if value is None:
            raise AdapterError("Vast.ai did not report a balance")
        return float(value)

    def market_price(self, gpu_type: str, count: int, disk_gb_needed: int | None) -> float | None:
        """What one GPU of this type rents for right now (the cheapest machine we would rent), or None."""
        if gpu_type not in GPUS:
            return None
        found = offers(gpu_type, count, disk_gb(disk_gb_needed), MAX_LOOKUP_USD)
        return round(found[0]["dph_total"] / count, 3) if found else None

    def credit_remaining(self, provider: Provider, used_usd: float = 0.0) -> CreditReading:
        cap_left = max(provider.spend_cap_usd - used_usd, 0.0)
        try:
            remaining, source = min(self._balance(), cap_left), CreditSource.API
        except Exception:  # noqa: BLE001
            remaining, source = cap_left, CreditSource.ESTIMATE
        return CreditReading(remaining, CreditUnit.USD, source, total=provider.spend_cap_usd)

    def submit(self, plan: AttemptPlan) -> dict[str, Any]:
        if not plan.package_url:
            raise AdapterError("Vast.ai needs R2 (the job downloads its package by URL)")
        if plan.gpu.type not in GPUS:
            raise AdapterError(f"unsupported Vast.ai GPU: {plan.gpu.type}")
        disk = disk_gb(plan.spec.disk_gb)
        limit = round(plan.gpu.usd_per_hour * plan.spec.gpu.count * COST_MARGIN, 3)
        found = offers(plan.gpu.type, plan.spec.gpu.count, disk, limit)
        if not found:
            raise AdapterError(f"no Vast.ai machine with {plan.gpu.type} at or under ${limit:.2f}/h right now")
        body = {"image": IMAGE, "disk": disk, "label": f"th-{plan.attempt_id[:8]}", "runtype": "args",
                "args": ["bash", "-c", start_script(plan)], "env": _env(plan), "cancel_unavail": True}
        last = ""
        for offer in found:
            try:
                made = _call("PUT", f"/asks/{offer['id']}/", body) or {}
            except AdapterError as e:  # taken by someone else since the search: try the next one
                last = str(e)
                if any(code in last for code in ("HTTP 404", "HTTP 410")):
                    continue
                raise
            if made.get("success") and made.get("new_contract"):
                return {"instance_id": made["new_contract"], "cost_per_hr": offer.get("dph_total"),
                        "gpu_name": offer.get("gpu_name")}
            last = str(made)[:200]
        raise AdapterError(redact(f"Vast.ai could not rent a {plan.gpu.type}: {last}"))

    def poll(self, ref: dict[str, Any]) -> AttemptState:
        try:
            data = _call("GET", f"/instances/{ref['instance_id']}/") or {}
        except AdapterError as e:
            if "HTTP 404" in str(e):
                return AttemptState(AttemptStatus.LOST, message="instance no longer exists")
            raise
        inst = data.get("instances") or {}
        if not inst:
            return AttemptState(AttemptStatus.LOST, message="instance no longer exists")
        status = inst.get("actual_status")  # None while provisioning, then loading, running
        if status == "exited":
            return AttemptState(AttemptStatus.FAILED, message=f"instance exited: {inst.get('status_msg') or ''}"[:300])
        if status in ("offline", "unknown"):
            return AttemptState(AttemptStatus.LOST, message=f"instance {status}")
        return AttemptState(AttemptStatus.RUNNING)

    def fetch_outputs(self, ref: dict[str, Any], dest: Path, result: dict | None = None) -> list[Path]:
        return []  # outputs always travel through R2

    def cancel(self, ref: dict[str, Any]) -> None:
        """Destroy, not stop: a stopped instance keeps billing its disk."""
        try:
            _call("DELETE", f"/instances/{ref['instance_id']}/")
        except AdapterError as e:
            if "HTTP 404" not in str(e):
                raise

    def max_session(self, provider: Provider) -> timedelta | None:
        return None

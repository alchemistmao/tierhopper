"""Puts TierHopper's cloud service on Railway, through the user's own `railway` command line.

Nothing here holds a Railway token: the `railway` program is already signed in on this computer and linked to
the project (`railway link`, once, in the folder that holds control.Dockerfile). Secret values are handed to it
on standard input, never on the command line, so they do not show up in the process list or in shell history.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

SERVICE = "control"
DASHBOARD = "dashboard"
DOCKERFILE = "control.Dockerfile"


class DeployError(Exception):
    pass


def run(*args: str, cwd: Path, stdin: str | None = None, timeout: int = 900) -> str:
    if not shutil.which("railway"):
        raise DeployError("the `railway` command is not installed: https://docs.railway.com/cli")
    proc = subprocess.run(["railway", *args], cwd=cwd, input=stdin, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise DeployError(f"railway {args[0]} failed: {(proc.stderr or proc.stdout).strip()[-600:]}")
    return proc.stdout


def service_names(cwd: Path) -> list[str]:
    try:
        status = json.loads(run("status", "--json", cwd=cwd))
    except (DeployError, ValueError) as e:
        raise DeployError("this folder is not linked to a Railway project. Run `railway link` here first.") from e
    return [edge["node"]["name"] for edge in status.get("services", {}).get("edges", [])]


def ensure_service(cwd: Path) -> bool:
    """True if the service had to be created."""
    if SERVICE in service_names(cwd):
        return False
    run("add", "--service", SERVICE, cwd=cwd)
    return True


def public_url(cwd: Path) -> str:
    """The service's https address; Railway gives it one the first time."""
    def listed() -> str | None:
        found = _domains(json.loads(run("domain", "list", "--service", SERVICE, "--json", cwd=cwd) or "null"))
        return f"https://{found[0]}" if found else None

    url = listed()
    if not url:
        run("domain", "--service", SERVICE, cwd=cwd)
        url = listed()
    if not url:
        raise DeployError("Railway gave the service no public address")
    return url


def _domains(data: object) -> list[str]:
    """Every host name in Railway's answer, whatever shape this version of the command gives it."""
    if isinstance(data, dict):
        own = [data["domain"]] if isinstance(data.get("domain"), str) else []
        return own + [d for value in data.values() for d in _domains(value)]
    if isinstance(data, list):
        return [d for item in data for d in _domains(item)]
    return []


def set_variables(values: dict[str, str], service: str, cwd: Path, redeploy: bool = False) -> None:
    for key, value in values.items():
        extra = [] if redeploy else ["--skip-deploys"]
        run("variable", "set", key, "--stdin", "--service", service, *extra, cwd=cwd, stdin=value)


def variable(name: str, service: str, cwd: Path) -> str | None:
    values = json.loads(run("variable", "list", "--service", service, "--json", cwd=cwd) or "{}")
    return values.get(name) if isinstance(values, dict) else None


def upload(cwd: Path) -> None:
    run("up", "--ci", "--service", SERVICE, cwd=cwd, timeout=1800)


def wait_until_up(url: str, seconds: int = 240) -> dict:
    """The service's own /health answer. Raises if it does not come up, or its scheduler has not passed."""
    deadline, last = time.time() + seconds, "no answer"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=10) as res:  # noqa: S310 - our own https url
                health = json.loads(res.read())
            if health.get("ok") and "tick" in health.get("scheduler", {}):
                return health
            last = f"up, scheduler not passed yet: {health}"
        except Exception as e:  # noqa: BLE001 - still starting
            last = f"{type(e).__name__}: {e}"
        time.sleep(5)
    raise DeployError(f"the service did not come up at {url}/health ({last})")

"""TierHopper job runner. Shipped inside every job package as `_tierhopper_runner.py`.

Standard library only: it runs on any provider image. Configuration comes from the
TH_RUNNER_CONFIG environment variable (JSON). It:
  1. restores the latest checkpoint (presigned GET) into the checkpoint dir, if any;
  2. runs the job entrypoint, streaming its output;
  3. sends heartbeats (progress, GPU metrics) to the ingest endpoint;
  4. uploads the checkpoint dir periodically and on exit (presigned PUT);
  5. stops the job gracefully before the provider's session deadline;
  6. uploads the declared outputs and the log, then reports how the attempt ended.
"""

from __future__ import annotations

import io
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

EXIT_STOPPED = 75  # stopped early (deadline or preemption) after saving a checkpoint

cfg = json.loads(os.environ.get("TH_RUNNER_CONFIG", "{}"))


def _secrets() -> dict:
    """The job's secrets, handed over by the provider in TH_SECRETS (JSON) or TH_SECRETS_B64. They are taken out
    of this process's environment at once and given to the job's own process only."""
    raw = os.environ.pop("TH_SECRETS", None)
    packed = os.environ.pop("TH_SECRETS_B64", None)
    if packed and not raw:
        import base64

        raw = base64.b64decode(packed).decode()
    try:
        found = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}


SECRETS = _secrets()
MASKED = sorted((v for v in SECRETS.values() if len(v) >= 4), key=len, reverse=True)


def mask(text: str) -> str:
    """A secret the job prints never leaves the machine: not in the log, the heartbeats or the provider's console."""
    for value in MASKED:
        text = text.replace(value, "***")
    return text
urls = cfg.get("urls", {})
work = Path.cwd()
ckpt_dir = work / cfg["checkpoint_dir"] if cfg.get("checkpoint_dir") else None
progress_file = work / cfg["progress_file"] if cfg.get("progress_file") else None
log_path = Path(tempfile.gettempdir()) / "tierhopper-job.log"
tail: deque[str] = deque(maxlen=50)
fresh: deque[str] = deque(maxlen=120)  # lines not yet sent with a heartbeat
reported: dict = {}  # the latest "TIERHOPPER_PROGRESS <done> <total>" the job printed
stop_reason: str | None = None
BOOT = time.time()  # the machine is up and this runner has started: the job's time counts from here
child: subprocess.Popen | None = None


def say(msg: str) -> None:
    print(f"[tierhopper] {msg}", flush=True)


def http(method: str, url: str, data: bytes | None = None, headers: dict | None = None,
         timeout: int = 120) -> bytes | None:
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == 3:
                say(f"{method} failed: HTTP {e.code}")
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                say(f"{method} failed: {type(e).__name__}")
        time.sleep(2 ** attempt)
    return None


def tar_bytes(paths: list[tuple[Path, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, arcname in paths:
            if path.exists():
                tar.add(path, arcname=arcname)
    return buf.getvalue()


def dir_signature(path: Path) -> tuple:
    if not path.is_dir():
        return ()
    return tuple(sorted((str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in path.rglob("*") if p.is_file()))


def read_progress() -> float | None:
    try:
        return max(0.0, min(1.0, float(progress_file.read_text().strip()))) if progress_file else None
    except (OSError, ValueError):
        return None


def gpu_metrics() -> dict:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,name",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10).stdout
        util, used, total, name = (x.strip() for x in out.splitlines()[0].split(",", 3))
        return {"gpu_util": float(util), "vram_used_mb": float(used), "vram_total_mb": float(total),
                "gpu_name": name}
    except Exception:  # noqa: BLE001
        return {}


# What a job may count on, on every provider and inside any image: the runner checks these on the machine it
# is on and installs the missing ones before the job starts. gcc/g++ are here because PyTorch compiles models
# at run time (vLLM stopped with "Failed to find C compiler" on a slim image, 2026-12-08).
BASELINE_TOOLS = {"git": "git", "curl": "curl", "wget": "wget", "gcc": "gcc", "g++": "g++"}  # command: apt package


def ensure_baseline() -> dict:
    """Install the baseline tools this machine lacks. Returns what was added and what is still missing."""
    missing = [tool for tool in BASELINE_TOOLS if not shutil.which(tool)]
    added: list[str] = []
    if missing and shutil.which("apt-get") and hasattr(os, "geteuid") and os.geteuid() == 0:
        say(f"this machine lacks {', '.join(missing)}: installing")
        packages = " ".join(BASELINE_TOOLS[t] for t in missing)
        subprocess.run("apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
                       f"--no-install-recommends {packages}", shell=True, capture_output=True, timeout=600)
        added = [t for t in missing if shutil.which(t)]
        missing = [t for t in missing if t not in added]
    if missing:
        say(f"WARNING: {', '.join(missing)} not on this machine and could not be installed")
    return {"added": added, "missing": missing}


def environment() -> dict:
    """The machine as it is, measured here (nothing assumed): sent once, when the run starts."""
    def version(package: str) -> str | None:
        try:
            from importlib.metadata import version as installed
            return installed(package)
        except Exception:  # noqa: BLE001 - not installed
            return None

    def first_line(command: list[str]) -> str | None:
        try:
            out = subprocess.run(command, capture_output=True, text=True, timeout=10).stdout.strip()
            return out.splitlines()[0][:120] if out else None
        except Exception:  # noqa: BLE001 - tool not there
            return None

    system = platform.platform()
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                system = line.split("=", 1)[1].strip('"')
    except OSError:
        pass
    facts: dict = {"os": system, "python": platform.python_version(), "cpus": os.cpu_count(),
                   "tools": sorted(t for t in (*BASELINE_TOOLS, "nvcc", "ffmpeg", "apt-get") if shutil.which(t)),
                   "packages": {p: version(p) for p in ("torch", "vllm", "transformers", "numpy") if version(p)},
                   "gcc": first_line(["gcc", "--version"]),
                   "driver": first_line(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"])}
    try:
        facts["ram_gb"] = round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30, 1)
        facts["disk_free_gb"] = round(shutil.disk_usage(work).free / 2**30, 1)
    except (OSError, ValueError, AttributeError):
        pass
    return {k: v for k, v in facts.items() if v not in (None, [], {})}


def heartbeat(kind: str, **extra) -> dict:
    """Report to the control plane. Returns its answer ({} when there is none)."""
    if not cfg.get("ingest_url"):
        return {}
    body = {"attempt_id": cfg.get("attempt_id"), "kind": kind, "progress": read_progress(), **gpu_metrics(), **extra}
    if reported.get("total"):
        body["counter"] = dict(reported)
    raw = http("POST", cfg["ingest_url"], json.dumps(body).encode(),
               {"Content-Type": "application/json", "Authorization": f"Bearer {cfg.get('ingest_token', '')}"},
               timeout=30)
    try:
        answer = json.loads(raw) if raw else {}
        return answer if isinstance(answer, dict) else {}
    except (ValueError, TypeError):
        return {}


def restore_checkpoint() -> bool:
    if not (ckpt_dir and urls.get("ckpt_get")):
        return False
    data = http("GET", urls["ckpt_get"])
    if not data:
        return False
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(ckpt_dir, filter="data")
    say(f"restored checkpoint ({len(data) // 1024} KB)")
    return True


last_ckpt_sig: tuple = ()


def save_checkpoint(force: bool = False) -> None:
    global last_ckpt_sig
    if not (ckpt_dir and urls.get("ckpt_put") and ckpt_dir.is_dir()):
        return
    sig = dir_signature(ckpt_dir)
    if not sig or (sig == last_ckpt_sig and not force):
        return
    data = tar_bytes([(p, str(p.relative_to(ckpt_dir))) for p in ckpt_dir.iterdir()])
    if http("PUT", urls["ckpt_put"], data) is not None:
        last_ckpt_sig = sig
        heartbeat("checkpoint", checkpoint_bytes=len(data))
        say(f"checkpoint saved ({len(data) // 1024} KB)")


def stop_child(reason: str) -> None:
    global stop_reason
    if stop_reason or child is None or child.poll() is not None:
        return
    stop_reason = reason
    say(f"stopping job: {reason}")
    os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=int(cfg.get("grace_seconds", 90)))
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)


def start_server(env: dict) -> subprocess.Popen | None:
    """Ephemeral OpenAI-compatible endpoint (vLLM) for the job's lifetime; None if not requested."""
    serve = cfg.get("serve")
    if not serve:
        return None
    port = int(serve.get("port", 8000))
    command = serve.get("command")
    if not command:
        try:
            import vllm  # noqa: F401
        except ImportError:
            say("installing vLLM…")
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "vllm"], check=True)
        args = " ".join(serve.get("args", []))
        command = (f"{sys.executable} -m vllm.entrypoints.openai.api_server --model {serve['model']} "
                   f"--port {port} --host 127.0.0.1 {args}")
    say(f"starting model server: {serve.get('model', 'custom')}")
    server_log = open(Path(tempfile.gettempdir()) / "tierhopper-server.log", "w")  # noqa: SIM115
    server = subprocess.Popen(command, shell=True, env=env, stdout=server_log, stderr=subprocess.STDOUT,
                              start_new_session=True)
    deadline = time.time() + int(serve.get("startup_timeout_s", 1800))
    while time.time() < deadline:
        if server.poll() is not None:
            raise RuntimeError("model server exited during startup")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                if resp.status == 200:
                    break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3)
    else:
        raise RuntimeError("model server did not become healthy in time")
    env["OPENAI_BASE_URL"] = f"http://127.0.0.1:{port}/v1"
    env["OPENAI_API_KEY"] = "EMPTY"
    env["TH_SERVED_MODEL"] = serve.get("model", "")
    say("model server ready")
    return server


def stop_server(server: subprocess.Popen | None) -> None:
    if server is None or server.poll() is not None:
        return
    os.killpg(server.pid, signal.SIGTERM)
    try:
        server.wait(timeout=30)
    except subprocess.TimeoutExpired:
        os.killpg(server.pid, signal.SIGKILL)
    say("model server stopped")


def pump(stream, log) -> None:
    for line in stream:
        line = mask(line)
        sys.stdout.write(line)
        sys.stdout.flush()
        log.write(line)
        text = line.rstrip("\n")
        tail.append(text)
        fresh.append(text)
        parts = text.split()
        if len(parts) == 3 and parts[0] == "TIERHOPPER_PROGRESS" and parts[1].isdigit() and parts[2].isdigit():
            # The job's own report (tierhopper_job): kept apart, so a burst of other output between two
            # heartbeats cannot push it out of the lines that are sent.
            reported.update(done=int(parts[1]), total=int(parts[2]))


def main() -> int:
    global child
    resumed = restore_checkpoint()
    env = {**os.environ, **cfg.get("env", {}), **SECRETS, "TH_RESUMED": "1" if resumed else "0"}
    if ckpt_dir:
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        env["TH_CHECKPOINT_DIR"] = str(ckpt_dir)
    if progress_file:
        env["TH_PROGRESS_FILE"] = str(progress_file)
    items = cfg.get("items") or []
    if items:  # this shard's share of `shard.over`
        items_file = work / ".tierhopper_items.json"
        items_file.write_text(json.dumps(items))
        env["TH_SHARD_ITEMS_FILE"] = str(items_file)
    env.pop("TH_RUNNER_CONFIG", None)
    # `from tierhopper_job import Progress` works from any folder of the job, not only its top one.
    env["PYTHONPATH"] = os.pathsep.join(x for x in (str(work), env.get("PYTHONPATH")) if x)

    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=stop_child, args=("preempted",)).start())
    baseline = ensure_baseline()
    if heartbeat("started", resumed=resumed, env={**environment(), "baseline": baseline}).get("stop"):
        # This run was withdrawn while it waited for a machine (the job moved on): do nothing.
        say("this run was withdrawn before it started; nothing to do")
        return 0
    started = time.time()
    try:
        server = start_server(env)
    except Exception as e:  # noqa: BLE001
        say(f"model server failed: {e}")
        heartbeat("exit", exit_code=1, reason="error", seconds=time.time() - started, tail=[f"model server: {e}"])
        return 1
    with log_path.open("w") as log:
        child = subprocess.Popen(cfg["entrypoint"], shell=True, cwd=work, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, bufsize=1, start_new_session=True)
        reader = threading.Thread(target=pump, args=(child.stdout, log), daemon=True)
        reader.start()
        deadline = BOOT + cfg["budget_s"] if cfg.get("budget_s") else None
        every_ckpt = int(cfg.get("checkpoint_every_s", 600))
        every_beat = int(cfg.get("heartbeat_every_s", 20))  # short jobs show progress too
        next_ckpt, next_beat = time.time() + every_ckpt, time.time() + every_beat
        while child.poll() is None:
            time.sleep(1)
            now = time.time()
            if deadline and now >= deadline:
                stop_child("session_limit")
            if now >= next_beat:
                lines = list(fresh)
                fresh.clear()
                heartbeat("progress", lines=lines)
                next_beat = now + every_beat
            if now >= next_ckpt:
                save_checkpoint()
                next_ckpt = now + every_ckpt
        reader.join(timeout=10)
    stop_server(server)
    code = child.returncode
    seconds = time.time() - started

    save_checkpoint(force=True)
    reason = stop_reason or ("completed" if code == 0 else "error")
    outputs = [(work / rel, rel.rstrip("/")) for rel in cfg.get("outputs", [])]
    if urls.get("results_put") and reason == "completed":
        data = tar_bytes(outputs)
        http("PUT", urls["results_put"], data)
        say(f"results uploaded ({len(data) // 1024} KB)")
    if urls.get("log_put"):
        http("PUT", urls["log_put"], log_path.read_bytes())
    heartbeat("exit", exit_code=code, reason=reason, seconds=seconds, tail=list(tail)[-20:])
    say(f"job ended: {reason} (exit {code}, {seconds:.0f}s)")
    return EXIT_STOPPED if reason in ("session_limit", "preempted") else code


if __name__ == "__main__":
    sys.exit(main())

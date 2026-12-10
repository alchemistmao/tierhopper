import json

from tierhopper.adapters import baseten_adapter as ba
from tierhopper.adapters.base import AttemptPlan
from tierhopper.models import AttemptStatus, GpuOffer
from tierhopper.registry import load_registry
from tierhopper.spec import JobSpec


def fake_api(monkeypatch, answers):
    calls = []

    def call(method, path, body=None, query=None):
        calls.append((method, path, body, query))
        for (m, prefix), answer in answers.items():
            if m == method and path.startswith(prefix):
                return answer(body, query) if callable(answer) else answer
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(ba, "_call", call)
    return calls


def plan():
    spec = JobSpec.model_validate({"name": "demo", "entrypoint": "run.py", "requirements": "requirements.txt",
                                   "gpu": {"min_vram_gb": 16}, "estimate_hours": 0.1, "timeout_minutes": 10,
                                   "progress": "none", "outputs": ["results"]})
    return AttemptPlan(attempt_id="abcdef123456", job_id="j1", spec=spec, package=b"x",
                       gpu=GpuOffer(type="T4", vram_gb=16, usd_per_hour=0.63), runner_config={"budget_s": 600},
                       package_url="https://r2.example/pkg?sig=1")


def test_submit_starts_a_training_job_that_downloads_the_package(monkeypatch):
    calls = fake_api(monkeypatch, {
        ("POST", "/training_projects/p1/jobs"): {"training_job": {"id": "tj1"}},
        ("POST", "/training_projects"): {"training_project": {"id": "p1"}},
    })
    ref = ba.BasetenAdapter().submit(plan())
    assert ref == {"project_id": "p1", "job_id": "tj1"}
    job = calls[1][2]["training_job"]
    assert job["compute"]["accelerator"] == {"accelerator": "T4", "count": 1}
    env = job["runtime"]["environment_variables"]
    assert env["TH_PACKAGE_URL"].startswith("https://r2.example") and json.loads(env["TH_RUNNER_CONFIG"])
    command = job["runtime"]["start_commands"][0]
    assert "pip install -q -r requirements.txt" in command and "_tierhopper_runner.py" in command


def test_status_and_credit(monkeypatch):
    fake_api(monkeypatch, {
        ("GET", "/training_projects/p1/jobs/tj1"): {"training_job": {"current_status": "TRAINING_JOB_PREEMPTED"}},
        ("GET", "/billing/usage_summary"): {"training_usage": {"credits_used": 1.5},
                                            "dedicated_usage": {"credits_used": 0.5}},
    })
    a = ba.BasetenAdapter()
    assert a.poll({"project_id": "p1", "job_id": "tj1"}).status == AttemptStatus.LOST
    from datetime import date
    assert ba.credit_used(today=date(2026, 3, 1)) == 2 * 2.0  # two 31-day windows from Jan 1
    provider = next(p for p in load_registry() if p.id == "baseten")
    assert provider.adapter == "baseten" and provider.kind == "credit_program"

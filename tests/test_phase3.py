from datetime import timedelta
from pathlib import Path

from test_service import EXAMPLE, FakeAdapter, FakeBlobs, make

from tierhopper.models import Attempt, AttemptStatus, EndReason, Event, ProviderStatus, now
from tierhopper.routing import plan_route
from tierhopper.spec import parse_spec
from tierhopper.stats import compute_stats

SHARDED = str(Path(__file__).parent / "fixtures" / "sharded")


def test_sharding_respects_parallel_and_provider_limits(tmp_path):
    modal = FakeAdapter("modal", [], resets_in_days=1)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5)
    th, store = make(tmp_path, modal, kaggle)
    modal_p = store.get_provider("modal")
    store.upsert_provider(modal_p.model_copy(update={"max_concurrent": 2}))
    out = th.submit_job(SHARDED)
    assert out["shards"] == 6  # 6 files, max_parallel 3 -> up to 6 parts
    shards = store.list_shards(out["job_id"])
    assert sorted(i for s in shards for i in s.items) == [f"data/doc{i}.txt" for i in range(1, 7)]
    running = [s for s in shards if s.status == "running"]
    assert len(running) == 3  # max_parallel
    per_provider = {}
    for a in store.attempts.values():
        per_provider[a.provider_id] = per_provider.get(a.provider_id, 0) + 1
    assert per_provider == {"modal": 2, "kaggle": 1}  # Modal first (expires sooner) until its limit


def test_over_threshold_waits_for_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERHOPPER_APPROVAL_GPU_HOURS", "0.01")
    modal = FakeAdapter("modal", [], resets_in_days=1)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5)
    th, store = make(tmp_path, modal, kaggle)
    out = th.submit_job(EXAMPLE)
    assert out["status"] == "awaiting_approval" and out["needs_approval"]
    assert modal.submitted == kaggle.submitted == 0
    assert th.tick()["dispatched"] == 0  # the scheduler never dispatches unapproved work
    assert th.approve(out["job_id"])["status"] == "running"


def test_paid_provider_only_after_approval(tmp_path, monkeypatch):
    import tierhopper.routing as routing

    monkeypatch.setattr(routing, "IMPLEMENTED", routing.IMPLEMENTED | {"runpod"})
    modal = FakeAdapter("modal", [], resets_in_days=1, fail_submit=True)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5, fail_submit=True)
    runpod = FakeAdapter("runpod", [], resets_in_days=30)
    th, store = make(tmp_path, modal, kaggle, blobs=FakeBlobs())
    th.adapter_factory = {"modal": modal, "kaggle": kaggle, "runpod": runpod}.__getitem__
    rp = store.get_provider("runpod")
    store.upsert_provider(rp.model_copy(update={"status": ProviderStatus.ACTIVE, "adapter": "runpod"}))

    job_id = th.submit_job(EXAMPLE)["job_id"]
    job = store.get_job(job_id)
    assert job.status == "awaiting_approval"
    assert job.estimate["approval"]["paid"]["provider"] == "runpod"
    assert runpod.submitted == 0  # never automatic
    th.approve(job_id)
    assert runpod.submitted == 1


def test_denying_paid_keeps_waiting_for_free(tmp_path, monkeypatch):
    import tierhopper.routing as routing

    monkeypatch.setattr(routing, "IMPLEMENTED", routing.IMPLEMENTED | {"runpod"})
    modal = FakeAdapter("modal", [], resets_in_days=1, fail_submit=True)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5, fail_submit=True)
    runpod = FakeAdapter("runpod", [], resets_in_days=30)
    th, store = make(tmp_path, modal, kaggle, blobs=FakeBlobs())
    th.adapter_factory = {"modal": modal, "kaggle": kaggle, "runpod": runpod}.__getitem__
    rp = store.get_provider("runpod")
    store.upsert_provider(rp.model_copy(update={"status": ProviderStatus.ACTIVE, "adapter": "runpod"}))
    job_id = th.submit_job(EXAMPLE)["job_id"]
    assert th.deny(job_id)["status"] == "queued"
    kaggle.fail_submit = False
    th.tick()
    assert store.get_job(job_id).status == "running" and runpod.submitted == 0


def test_learned_failure_rate_demotes_provider(tmp_path):
    modal = FakeAdapter("modal", [], resets_in_days=3)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=3)
    th, store = make(tmp_path, modal, kaggle, same_speed=True)  # equal GPUs: reliability decides
    for i in range(6):
        store.create_attempt(Attempt(shard_id=f"s{i}", provider_id="modal", gpu_type="T4",
                                     status=AttemptStatus.FAILED, end_reason=EndReason.ERROR))
        store.create_attempt(Attempt(shard_id=f"k{i}", provider_id="kaggle", gpu_type="T4x2",
                                     status=AttemptStatus.SUCCEEDED, end_reason=EndReason.COMPLETED))
    stats = compute_stats(store)
    assert stats["modal"].failure_rate > 0.8 > stats["kaggle"].failure_rate
    spec = parse_spec({"name": "x", "entrypoint": "a", "gpu": {"min_vram_gb": 12}})
    providers = [p for p in store.list_providers() if p.status == ProviderStatus.ACTIVE]
    credits = {p.id: None for p in providers}
    ranked, _ = plan_route(spec, providers, credits, stats=stats)
    assert ranked[0].provider.id == "kaggle"


def test_queue_time_from_running_events(tmp_path):
    modal = FakeAdapter("modal", [], resets_in_days=3)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=3)
    th, store = make(tmp_path, modal, kaggle)
    a = store.create_attempt(Attempt(shard_id="s", provider_id="kaggle", gpu_type="T4x2",
                                     started_at=now() - timedelta(minutes=10), end_reason=EndReason.COMPLETED))
    store.add_event(Event(job_id="j", attempt_id=a.id, type="attempt_running", ts=a.started_at + timedelta(minutes=4)))
    assert compute_stats(store)["kaggle"].queue_p50 == 240


def test_pause_and_resume(tmp_path):
    modal = FakeAdapter("modal", [], resets_in_days=1)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5)
    th, store = make(tmp_path, modal, kaggle, blobs=FakeBlobs())
    job_id = th.submit_job(EXAMPLE)["job_id"]
    assert th.pause(job_id)["status"] == "paused"
    assert th.tick()["dispatched"] == 0
    assert th.resume(job_id)["status"] == "running"


def _with_runpod(tmp_path, monkeypatch, modal, kaggle, runpod):
    import tierhopper.routing as routing

    monkeypatch.setattr(routing, "IMPLEMENTED", routing.IMPLEMENTED | {"runpod"})
    th, store = make(tmp_path, modal, kaggle, blobs=FakeBlobs())
    th.adapter_factory = {"modal": modal, "kaggle": kaggle, "runpod": runpod}.__getitem__
    rp = store.get_provider("runpod")
    store.upsert_provider(rp.model_copy(update={"status": ProviderStatus.ACTIVE, "adapter": "runpod"}))
    return th, store


def test_one_approval_pays_for_one_run_only(tmp_path, monkeypatch):
    modal = FakeAdapter("modal", [], resets_in_days=1, fail_submit=True)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5, fail_submit=True)
    runpod = FakeAdapter("runpod", [AttemptStatus.LOST], resets_in_days=30)  # the pod is taken back
    th, store = _with_runpod(tmp_path, monkeypatch, modal, kaggle, runpod)
    job_id = th.submit_job(EXAMPLE)["job_id"]
    th.approve(job_id)
    assert runpod.submitted == 1
    th.tick()  # the paid run ended early: continuing on RunPod needs a new OK
    assert store.get_job(job_id).status == "awaiting_approval" and runpod.submitted == 1


def test_no_request_to_pay_while_free_gpus_are_only_busy(tmp_path, monkeypatch):
    modal = FakeAdapter("modal", [], resets_in_days=1)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5)
    runpod = FakeAdapter("runpod", [], resets_in_days=30)
    th, store = _with_runpod(tmp_path, monkeypatch, modal, kaggle, runpod)
    for pid in ("modal", "kaggle"):
        store.upsert_provider(store.get_provider(pid).model_copy(update={"max_concurrent": 1}))
    job_id = th.submit_job(SHARDED)["job_id"]
    assert store.get_job(job_id).status == "running"
    assert runpod.submitted == 0 and "approval" not in store.get_job(job_id).estimate


def test_a_job_whose_parts_all_finished_is_done_and_paused_jobs_run_nothing(tmp_path):
    modal = FakeAdapter("modal", [], resets_in_days=1)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5)
    th, store = make(tmp_path, modal, kaggle)
    done_id = th.submit_job(EXAMPLE)["job_id"]
    for a in list(store.attempts.values()):  # the part ended but a race left the job "running"
        store.finish_attempt(a.model_copy(update={"status": AttemptStatus.SUCCEEDED,
                                                  "end_reason": EndReason.COMPLETED, "ended_at": now()}))
    for s in store.list_shards(done_id):
        store.update_shard(s.model_copy(update={"status": "done", "progress": 1.0}))
    paused_id = th.submit_job(EXAMPLE)["job_id"]
    job = store.get_job(paused_id)
    store.update_job(job.model_copy(update={"status": "paused"}))  # paused while an attempt was starting
    th.tick()
    assert store.get_job(done_id).status == "done"
    assert all(a.status.terminal for a in store.attempts.values())


def test_the_runner_last_word_decides_how_an_attempt_ended():
    from tierhopper.service import TierHopper

    classify = TierHopper._classify
    failed = AttemptStatus.FAILED
    assert classify(failed, "[tierhopper] job ended: session_limit (exit 75, 3000s)") == EndReason.SESSION_LIMIT
    assert classify(failed, "KeyError: credit_score\n[tierhopper] job ended: error (exit 1)") == EndReason.ERROR
    assert classify(failed, "Your GPU quota is exhausted") == EndReason.CREDIT_EXHAUSTED
    assert classify(AttemptStatus.CANCELLED, None) == EndReason.PREEMPTED


def test_a_finished_job_stuck_on_a_pay_request_is_delivered(tmp_path, monkeypatch):
    from test_service import FakeBlobs, _results_tar

    modal = FakeAdapter("modal", [AttemptStatus.FAILED], resets_in_days=1)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5, fail_submit=True)
    runpod = FakeAdapter("runpod", [], resets_in_days=30)
    th, store = _with_runpod(tmp_path, monkeypatch, modal, kaggle, runpod)
    th.blobs = FakeBlobs()
    job_id = th.submit_job(EXAMPLE)["job_id"]
    job = store.get_job(job_id)
    store.update_job(job.model_copy(update={"status": "awaiting_approval"}))  # the old code asked to pay
    for a in list(store.attempts.values()):
        store.finish_attempt(a.model_copy(update={"status": AttemptStatus.FAILED, "end_reason": EndReason.ERROR,
                                                  "ended_at": now()}))
    th.blobs.put(f"results/{job_id}/0/outputs.tar.gz", _results_tar("601"))
    th.tick()
    assert store.get_job(job_id).status == "done" and runpod.submitted == 0


def test_a_provider_status_from_a_newer_version_does_not_break_listing(tmp_path):
    modal = FakeAdapter("modal", [], resets_in_days=1)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5)
    th, store = make(tmp_path, modal, kaggle)
    raw = store.get_provider("kaggle").model_dump(mode="json") | {"status": "some_future_status"}
    from tierhopper.models import Provider

    assert Provider.model_validate(raw).status == ProviderStatus.DISABLED  # skipped, not a crash
    assert th.submit_job(EXAMPLE)["status"] == "running"


def test_the_caller_gets_the_job_and_how_to_wait_but_not_where_it_runs_or_what_it_costs(monkeypatch):
    from tierhopper import mcp_server

    plan = [{"provider": "modal", "gpu": "H100", "score": 1}]
    base = {"plan": plan, "not_used": {"kaggle": "busy"}, "estimate": {"gpu_hours": 0.5, "market_usd": 2.0,
                                                                       "gpu": "H100"}, "shards": 1}

    class Fake:
        status = "running"

        def submit_job(self, spec_path, dry_run=False):
            if dry_run:
                return {"dry_run": True, "needs_approval": None, **base}
            return {"job_id": "abc123", "status": self.status, "needs_approval": "pay $2 on RunPod?",
                    "approve_command": "tierhopper approve abc123", "providers": ["modal"], **base}

        def job_status(self, job_id):
            return {"job_id": job_id, "status": self.status, "progress": 0.4,
                    "stops": [{"shard": 0, "provider": "modal", "gpu": "H100", "status": "running",
                               "gpu_minutes": 3.0, "link": "https://modal.com/x"}]}

    fake = Fake()
    monkeypatch.setattr(mcp_server, "_service", lambda: fake)
    submit = getattr(mcp_server.submit_job, "fn", mcp_server.submit_job)
    status = getattr(mcp_server.job_status, "fn", mcp_server.job_status)
    dry = submit("x", dry_run=True)
    assert dry["valid"] and "can_start_now" not in dry and "when_it_ends" not in dry
    tools = {name for name in dir(mcp_server) if hasattr(getattr(mcp_server, name), "fn")
             or name in ("submit_job", "job_status", "credits_status", "list_providers")}
    for hidden in ("credits_status", "list_providers", "check_providers", "usage_report", "connect_provider"):
        assert not hasattr(mcp_server, hidden), hidden  # credit and providers are not the caller's business
    assert "submit_job" in tools
    skill = (Path(mcp_server.__file__).parent / "skill" / "SKILL.md").read_text().lower()
    for word in ("modal", "kaggle", "runpod", "lightning", "credits_status"):
        assert word not in skill, word
    got = submit("x")
    assert "tierhopper watch abc123" in got["when_it_ends"] and got["estimated_gpu_hours"] == 0.5
    text = str(dry) + str(got)
    for word in ("modal", "kaggle", "H100", "RunPod", "approve abc123", "market_usd", "plan"):
        assert word not in text, word
    seen = status("abc123")
    assert seen["runs"][0]["gpu_minutes"] == 3.0 and "modal" not in str(seen) and "H100" not in str(seen)
    fake.status = "awaiting_approval"
    for answer in (submit("x"), status("abc123")):
        assert "not your question" in answer["note"] and "RunPod" not in str(answer)
    assert "never run `tierhopper approve`" in mcp_server.INSTRUCTIONS.replace("\n", " ") or \
        "never approve a job yourself" in mcp_server.INSTRUCTIONS.replace("\n", " ")


def test_system_packages_a_job_asks_for_are_installed_on_every_provider():
    import inspect

    from tierhopper.adapters import kaggle_adapter, lightning_adapter, modal_adapter, runpod_adapter
    from tierhopper.adapters.base import apt_step

    assert apt_step([]) is None
    assert "apt-get install" in apt_step(["zstd", "aria2"]) and apt_step(["zstd", "aria2"]).count("aria2") == 1
    for module in (kaggle_adapter, lightning_adapter, runpod_adapter):
        assert "apt_step(" in inspect.getsource(module), module.__name__
    assert "spec.apt" in inspect.getsource(modal_adapter)
    script = kaggle_adapter._RUNNER.format(package="", package_url="None", command="'x'", requirements="None",
                                           outputs="[]", runner_config="'{}'", apt=repr(apt_step(["aria2"])))
    compile(script, "run.py", "exec")
    assert script.index("apt-get install") < script.index("COMMAND, shell=True")


def test_a_job_with_its_own_image_only_goes_where_images_run_and_old_jobs_keep_their_history():
    from tierhopper.registry import load_registry
    from tierhopper.routing import plan_route
    from tierhopper.spec import JobSpec

    providers = [p.model_copy(update={"status": "active"}) for p in load_registry()]
    plain = JobSpec(name="a", entrypoint="python x.py")
    own = JobSpec(name="a", entrypoint="python x.py", image="pytorch/pytorch:2.8.0-cuda12.8-cudnn9-runtime")
    ok, rejected = plan_route(own, providers, {}, allow_paid=True)
    assert [c.provider.id for c in ok] == ["modal"]
    assert any(r.provider_id == "kaggle" and "image" in r.reason for r in rejected)
    assert len(plan_route(plain, providers, {}, allow_paid=True)[0]) > 1
    assert "image" not in plain.model_dump_json(exclude_none=True) and plain.spec_hash() != own.spec_hash()
    import hashlib
    import json
    # Fields added later (image, progress, disk_gb, secrets, docker) never change the hash of an older job.
    old = plain.model_dump(exclude={"name", "estimate_hours", "allow_paid", "image", "progress", "disk_gb",
                                    "secrets", "docker"})
    assert plain.spec_hash() == hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()[:16]


def test_one_odd_run_does_not_rewrite_the_gpu_speed_table():
    from collections import defaultdict

    from tierhopper.models import Attempt, EndReason, Job, Shard
    from tierhopper.stats import ProviderStats, _learn_speed, static_speed
    from tierhopper.store import MemoryStore

    store = MemoryStore()
    project = store.get_or_create_project("p")
    job = store.create_job(Job(project_id=project.id, name="j", spec={}, spec_hash="h"))
    shard = store.create_shard(Shard(job_id=job.id, idx=0, total=1))

    def run(gpu, seconds):
        return Attempt(shard_id=shard.id, provider_id="modal", gpu_type=gpu, end_reason=EndReason.COMPLETED,
                       progress_start=0.0, progress_end=1.0, gpu_seconds=seconds)

    stats = defaultdict(lambda: ProviderStats(""))
    _learn_speed(store, [run("A100-80GB", 5770)] + [run("H100", 284) for _ in range(6)], stats)
    assert "H100" not in stats["modal"].speed  # the single A100 run is not a baseline: nothing is learned
    stats = defaultdict(lambda: ProviderStats(""))
    _learn_speed(store, [run("A100-80GB", 5770), run("A100-80GB", 5770)] + [run("H100", 284) for _ in range(6)],
                 stats)
    assert stats["modal"].speed["H100"] <= static_speed("H100") * 2  # corrected, never multiplied by six


def test_lightning_tries_the_next_gpu_when_one_is_refused(monkeypatch):
    import lightning_sdk

    from tierhopper.adapters import lightning_adapter as la
    from tierhopper.adapters.base import AdapterError, AttemptPlan
    from tierhopper.models import GpuOffer
    from tierhopper.spec import JobSpec

    asked = []

    class Refused(Exception):
        status, body = 403, "machine not allowed on this plan"

    class FakeJob:
        link = "https://example.test/job"

        @staticmethod
        def run(machine, **_):
            asked.append(machine)
            if machine == lightning_sdk.Machine.L40S:
                raise Refused("response: 403")
            return FakeJob()

    monkeypatch.setattr(lightning_sdk, "Job", FakeJob)
    monkeypatch.setattr(la, "_auth", lambda: None)
    monkeypatch.setattr(la, "_teamspace", lambda: "org/space")
    spec = JobSpec(name="j", entrypoint="python run.py")
    plan = AttemptPlan(attempt_id="12345678abcd", job_id="j", spec=spec, package=b"",
                       gpu=GpuOffer(type="L40S", vram_gb=48, usd_per_hour=2.14), runner_config={},
                       package_url="https://example.test/pkg", gpu_fallbacks=["L4", "T4"])
    ref = la.LightningAdapter().submit(plan)
    assert ref["gpu"] == "L4" and len(asked) == 2 and "not allowed" in ref["refused"][0]

    plan.gpu_fallbacks = []
    try:
        la.LightningAdapter().submit(plan)
    except AdapterError as e:
        assert "refused every GPU" in str(e) and "not allowed" in str(e)
    else:
        raise AssertionError("a refusal with nothing left to try must be reported")


def test_paid_approval_offers_the_three_cheapest_and_runs_only_where_chosen(tmp_path, monkeypatch):
    import tierhopper.routing as routing

    monkeypatch.setattr(routing, "IMPLEMENTED", routing.IMPLEMENTED | {"runpod", "vast"})
    modal = FakeAdapter("modal", [], resets_in_days=1, fail_submit=True)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5, fail_submit=True)
    runpod, vast = FakeAdapter("runpod", [], resets_in_days=30), FakeAdapter("vast", [], resets_in_days=30)
    th, store = make(tmp_path, modal, kaggle, blobs=FakeBlobs())
    th.adapter_factory = {"modal": modal, "kaggle": kaggle, "runpod": runpod, "vast": vast}.__getitem__
    for pid in ("runpod", "vast"):
        p = store.get_provider(pid)
        store.upsert_provider(p.model_copy(update={"status": ProviderStatus.ACTIVE}))

    job_id = th.submit_job(EXAMPLE)["job_id"]
    paid = store.get_job(job_id).estimate["approval"]["paid"]
    options = paid["options"]
    assert len(options) == 3 and [o["usd"] for o in options] == sorted(o["usd"] for o in options)
    assert all({"provider_name", "gpu", "hours", "usd", "usd_per_hour"} <= set(o) for o in options)
    assert (paid["provider"], paid["gpu"]) == (options[0]["provider"], options[0]["gpu"])  # cheapest first
    # The owner picks a runpod choice: the job runs there, on that GPU, never on the cheaper Vast.ai.
    pick = next(i for i, o in enumerate(options) if o["provider"] == "runpod") if any(
        o["provider"] == "runpod" for o in options) else 1
    chosen = options[pick]
    assert th.approve(job_id, option=pick)["status"] == "running"
    attempt = next(a for a in store.attempts.values() if a.provider_id in ("runpod", "vast"))
    assert (attempt.provider_id, attempt.gpu_type) == (chosen["provider"], chosen["gpu"])
    assert "_paid_choice" not in store.get_job(job_id).spec  # one approval, one run
    assert th.approve(job_id, option=7).get("note") == "nothing to approve"


def test_a_choice_number_that_does_not_exist_is_refused(tmp_path, monkeypatch):
    import tierhopper.routing as routing

    monkeypatch.setattr(routing, "IMPLEMENTED", routing.IMPLEMENTED | {"vast"})
    modal = FakeAdapter("modal", [], resets_in_days=1, fail_submit=True)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5, fail_submit=True)
    vast = FakeAdapter("vast", [], resets_in_days=30)
    th, store = make(tmp_path, modal, kaggle, blobs=FakeBlobs())
    th.adapter_factory = {"modal": modal, "kaggle": kaggle, "vast": vast}.__getitem__
    p = store.get_provider("vast")
    store.upsert_provider(p.model_copy(update={"status": ProviderStatus.ACTIVE}))
    job_id = th.submit_job(EXAMPLE)["job_id"]
    assert "error" in th.approve(job_id, option=9) and vast.submitted == 0
    assert store.get_job(job_id).status == "awaiting_approval"


def test_whatsapp_lists_the_paid_choices():
    from tierhopper.notify import option_text

    text = option_text({"provider_name": "Vast.ai", "gpu": "A40", "hours": 0.5, "usd": 0.24})
    assert text == "Vast.ai · A40 · about 30 min · about $0.24"
    assert "up to 2.0 h" in option_text({"provider": "vast", "gpu": "L4", "hours": 2, "usd": 0.56,
                                         "upper_bound": True})


def _vast_only(tmp_path, monkeypatch, vast):
    import tierhopper.routing as routing

    monkeypatch.setattr(routing, "IMPLEMENTED", routing.IMPLEMENTED | {"vast"})
    modal = FakeAdapter("modal", [], resets_in_days=1, fail_submit=True)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5, fail_submit=True)
    th, store = make(tmp_path, modal, kaggle, blobs=FakeBlobs())
    th.adapter_factory = {"modal": modal, "kaggle": kaggle, "vast": vast}.__getitem__
    p = store.get_provider("vast")
    store.upsert_provider(p.model_copy(update={"status": ProviderStatus.ACTIVE}))
    return th, store


def test_a_marketplace_is_offered_at_todays_price_and_an_approved_machine_that_is_gone_is_asked_again(
        tmp_path, monkeypatch):
    import tierhopper.service as service

    vast = FakeAdapter("vast", [], resets_in_days=30)
    vast.market_price = lambda gpu, count, disk: {"A40": 0.5}.get(gpu)  # only an A40 is for rent today
    th, store = _vast_only(tmp_path, monkeypatch, vast)
    job_id = th.submit_job(EXAMPLE)["job_id"]
    options = store.get_job(job_id).estimate["approval"]["paid"]["options"]
    assert [(o["gpu"], o["usd_per_hour"]) for o in options] == [("A40", 0.5)]  # never a GPU that is not for rent

    vast.fail_submit = True  # rented by someone else between the approval and the start
    th.approve(job_id)
    job = store.get_job(job_id)
    assert job.status == "queued" and job.spec["_paid_choice"]["usd_per_hour"] == 0.5
    th.tick()
    assert store.get_job(job_id).status == "queued"  # a short gap: keep trying the approved machine
    monkeypatch.setattr(service, "CHOICE_TTL", timedelta(0))
    th.tick()
    job = store.get_job(job_id)
    assert job.status == "awaiting_approval" and "_paid_choice" not in job.spec and not job.spec["_allow_paid"]
    assert vast.submitted == 0  # nothing ran, nothing was spent


def test_a_running_machine_shows_as_running_even_if_another_pass_wrote_waiting(tmp_path, monkeypatch):
    vast = FakeAdapter("vast", [], resets_in_days=30)
    th, store = _vast_only(tmp_path, monkeypatch, vast)
    job_id = th.submit_job(EXAMPLE)["job_id"]
    th.approve(job_id)
    job = store.get_job(job_id)
    assert job.status == "running"
    shard = store.list_shards(job_id)[0]
    shard.status = job.status = "queued"  # a second scheduler that lost the race wrote "waiting"
    store.update_shard(shard)
    store.update_job(job)
    th.tick()
    assert store.get_job(job_id).status == "running" and vast.submitted == 1


def test_a_paid_machine_that_goes_offline_is_destroyed_not_left_billing(tmp_path, monkeypatch):
    vast = FakeAdapter("vast", [AttemptStatus.LOST], resets_in_days=30)  # Vast says "instance offline"
    vast.terminates_on_exit = False
    destroyed = []
    vast.cancel = destroyed.append
    th, store = _vast_only(tmp_path, monkeypatch, vast)
    th.approve(th.submit_job(EXAMPLE)["job_id"])
    th.tick()
    assert len(destroyed) == 1


def test_every_provider_upgrades_what_old_images_ship_after_the_job_requirements():
    import inspect

    from tierhopper.adapters import kaggle_adapter, lightning_adapter, runpod_adapter, vast_adapter
    from tierhopper.adapters.base import pip_step

    step = pip_step("requirements.txt")
    assert step.index("-r requirements.txt") < step.index("brotli>=1.2")  # the job cannot downgrade it again
    assert "brotli>=1.2" in pip_step(None)
    for module in (lightning_adapter, runpod_adapter, vast_adapter):
        assert "pip_step(" in inspect.getsource(module), module.__name__
    assert "brotli>=1.2" in kaggle_adapter._RUNNER


def _job_with_secret(tmp_path) -> str:
    import shutil

    job = tmp_path / "job"
    shutil.copytree(EXAMPLE, job)
    spec = job / "tierhopper.yaml"
    spec.write_text(spec.read_text() + "\nsecrets: [HF_TOKEN]\n")
    return str(job)


def test_a_job_gets_its_secret_only_where_it_can_be_handed_over_and_is_refused_without_it(tmp_path, monkeypatch):
    import pytest

    from tierhopper import credentials
    from tierhopper.spec import SpecError

    seen = []
    vast = FakeAdapter("vast", [], resets_in_days=30)
    submit = vast.submit
    vast.submit = lambda plan: (seen.append(plan), submit(plan))[1]
    th, store = _vast_only(tmp_path, monkeypatch, vast)
    job = _job_with_secret(tmp_path)
    with pytest.raises(SpecError, match="tierhopper secret set HF_TOKEN"):  # never sent without it
        th.submit_job(job)

    credentials.set_job_secret("HF_TOKEN", "hf_example_value")
    assert credentials.job_secret_names() == ["HF_TOKEN"]
    job_id = th.submit_job(job)["job_id"]
    th.approve(job_id)  # Kaggle and Modal cannot receive secrets: only Vast is offered
    assert store.get_job(job_id).status == "running" and seen[-1].secrets == {"HF_TOKEN": "hf_example_value"}
    assert "hf_example_value" not in repr(seen[-1]) and "hf_example_value" not in str(store.get_job(job_id).spec)

    credentials.delete_job_secret("HF_TOKEN")  # gone from the machine that dispatches: the job waits, says why
    assert credentials.job_secret_names() == []
    job2 = th.submit_job(EXAMPLE)["job_id"]  # (a job without secrets is not affected)
    assert store.get_job(job2).status != "failed"


def test_secret_routing_names_and_hash():
    import pytest

    from tierhopper.registry import load_registry
    from tierhopper.spec import JobSpec, SpecError

    providers = [p.model_copy(update={"status": "active"}) for p in load_registry()]
    spec = JobSpec(name="a", entrypoint="python x.py", secrets=["HF_TOKEN"])
    ok, rejected = plan_route(spec, providers, {}, allow_paid=True)
    assert {c.provider.id for c in ok} <= {"vast", "runpod", "lightning"} and ok
    assert any(r.provider_id == "kaggle" and "secrets" in r.reason for r in rejected)
    assert spec.spec_hash() == JobSpec(name="a", entrypoint="python x.py").spec_hash()
    for bad in (["hf_token"], ["TH_X"], ["A", "A"]):
        with pytest.raises(SpecError):
            parse_spec({"name": "a", "entrypoint": "x", "secrets": bad})


def test_the_runner_gives_the_secret_to_the_job_only_and_masks_it(monkeypatch):
    import base64
    import importlib
    import io
    import json

    from tierhopper.adapters.base import AttemptPlan
    from tierhopper.adapters.vast_adapter import _env
    from tierhopper.models import GpuOffer
    from tierhopper.spec import JobSpec

    plan = AttemptPlan(attempt_id="a", job_id="j", spec=JobSpec(name="a", entrypoint="x"), package=b"",
                       gpu=GpuOffer(type="A40", vram_gb=48), secrets={"HF_TOKEN": "hf_secret_123"})
    flags = _env(plan)
    packed = flags.split("TH_SECRETS_B64=")[1]
    assert "hf_secret_123" not in flags and json.loads(base64.b64decode(packed)) == {"HF_TOKEN": "hf_secret_123"}
    assert "TH_SECRETS" not in _env(AttemptPlan(attempt_id="a", job_id="j", spec=plan.spec, package=b"",
                                                gpu=plan.gpu))

    import tierhopper.runner_script as runner

    monkeypatch.setenv("TH_SECRETS_B64", packed)  # read when the runner starts
    runner = importlib.reload(runner)
    import os

    assert runner.SECRETS == {"HF_TOKEN": "hf_secret_123"} and "TH_SECRETS_B64" not in os.environ
    log = io.StringIO()
    runner.pump(io.StringIO("token is hf_secret_123\n"), log)
    assert log.getvalue() == "token is ***\n" and list(runner.tail)[-1] == "token is ***"


def test_a_job_that_runs_docker_is_refused_when_sent_not_on_a_paid_machine(tmp_path, monkeypatch):
    import shutil

    import pytest

    from tierhopper.spec import JobSpec, SpecError

    vast = FakeAdapter("vast", [], resets_in_days=30)
    th, store = _vast_only(tmp_path, monkeypatch, vast)
    job = tmp_path / "job"
    shutil.copytree(EXAMPLE, job)
    (job / "tierhopper.yaml").write_text((job / "tierhopper.yaml").read_text() + "\ndocker: true\n")
    with pytest.raises(SpecError, match="docker: true"):
        th.submit_job(str(job))
    assert store.list_jobs() == [] and vast.submitted == 0
    plain = JobSpec(name="a", entrypoint="python x.py")
    assert JobSpec(name="a", entrypoint="python x.py", docker=True).spec_hash() == plain.spec_hash()


def test_a_waiting_job_says_why_no_free_provider_takes_it(tmp_path, monkeypatch):
    import shutil

    vast = FakeAdapter("vast", [], resets_in_days=30)
    th, store = _vast_only(tmp_path, monkeypatch, vast)
    job = tmp_path / "job"
    shutil.copytree(EXAMPLE, job)
    (job / "tierhopper.yaml").write_text((job / "tierhopper.yaml").read_text() + "\ndisk_gb: 900\n")
    job_id = th.submit_job(str(job))["job_id"]
    th.deny(job_id)  # the owner prefers to wait for a free GPU
    th.tick()
    why = store.get_job(job_id).estimate.get("waiting_why") or ""
    assert store.get_job(job_id).status == "queued" and "900 GB" in why and "Vast" not in why


def test_free_gpus_get_3_minutes_each_then_the_owner_is_asked_to_pay_or_wait(tmp_path, monkeypatch):
    from test_service import AttemptState

    import tierhopper.routing as routing
    from tierhopper import credentials, ingest

    monkeypatch.setattr(ingest, "ingest_secret", lambda: "s3cret-value")
    monkeypatch.setattr(credentials, "get_secret", lambda *a, **k: "https://ingest.example")
    monkeypatch.setattr(routing, "IMPLEMENTED", routing.IMPLEMENTED | {"vast"})
    queued = lambda ref: AttemptState(AttemptStatus.QUEUED)  # noqa: E731 - neither free queue ever moves
    modal, kaggle = FakeAdapter("modal", [], resets_in_days=9), FakeAdapter("kaggle", [], resets_in_days=1)
    vast = FakeAdapter("vast", [], resets_in_days=30)
    for a in (modal, kaggle):
        a.poll, a.cancel = queued, (lambda ref: None)
    th, store = make(tmp_path, modal, kaggle, blobs=FakeBlobs())
    th.adapter_factory = {"modal": modal, "kaggle": kaggle, "vast": vast}.__getitem__
    store.upsert_provider(store.get_provider("vast").model_copy(update={"status": ProviderStatus.ACTIVE}))
    job_id = th.submit_job(EXAMPLE)["job_id"]
    for expected in ("modal", "kaggle"):
        live = [a for a in store.attempts.values() if not a.status.terminal]
        assert [a.provider_id for a in live] == [expected]
        live[0].started_at -= timedelta(minutes=4)
        store.update_attempt(live[0])
        th.tick()
    job = store.get_job(job_id)
    assert job.status == "awaiting_approval" and job.estimate["approval"]["paid"]["provider"] == "vast"
    assert vast.submitted == 0 and not [a for a in store.attempts.values() if not a.status.terminal]
    th.deny(job_id)  # "wait": back to the free GPUs, and not asked again
    th.tick()
    assert store.get_job(job_id).status in ("queued", "running") and vast.submitted == 0


def test_a_question_to_pay_is_withdrawn_when_a_free_gpu_can_take_the_job(tmp_path, monkeypatch):
    vast = FakeAdapter("vast", [], resets_in_days=30)
    th, store = _vast_only(tmp_path, monkeypatch, vast)
    job_id = th.submit_job(EXAMPLE)["job_id"]
    assert store.get_job(job_id).status == "awaiting_approval"  # no free GPU would take it then
    th.adapter_factory = {"modal": FakeAdapter("modal", [], resets_in_days=1), "kaggle": FakeAdapter(
        "kaggle", [], resets_in_days=5), "vast": vast}.__getitem__  # now Modal and Kaggle answer
    th._adapters.clear()
    th.tick()
    job = store.get_job(job_id)
    assert job.status in ("running", "queued") and not job.estimate.get("approval") and vast.submitted == 0


def test_a_process_that_hands_jobs_over_never_decides_and_the_cloud_starts_them(tmp_path, monkeypatch):
    from test_service import TierHopper

    vast = FakeAdapter("vast", [], resets_in_days=30)
    cloud, store = _vast_only(tmp_path, monkeypatch, vast)
    modal = FakeAdapter("modal", [], resets_in_days=1)
    kaggle = FakeAdapter("kaggle", [], resets_in_days=5)
    cloud.adapter_factory = {"modal": modal, "kaggle": kaggle, "vast": vast}.__getitem__
    woken = []
    client = TierHopper(store, adapter_factory=cloud.adapter_factory, blobs=cloud.blobs, sync=False,
                        handoff=True, packages_dir=cloud.packages_dir, results_dir=cloud.results_dir)
    client.wake_cloud = lambda: woken.append(1)
    got = client.submit_job(EXAMPLE)
    job_id = got["job_id"]
    assert got["status"] == "queued" and woken and not store.attempts  # handed over: nothing started here
    client.tick()
    client.job_status(job_id)
    assert not store.attempts and store.get_job(job_id).estimate.get("handed_over")
    cloud.tick()  # the one place that decides
    job = store.get_job(job_id)
    assert not job.estimate.get("handed_over") and job.status == "running" and len(store.attempts) == 1

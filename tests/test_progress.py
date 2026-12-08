from test_service import EXAMPLE, FakeAdapter, make

from tierhopper import ingest
from tierhopper.progress import parse_counter


def _sent_before_the_contract(store, job_id):
    """A job stored before `progress:` existed: its free-text counters ("page 3 of 9") are still read."""
    job = store.get_job(job_id)
    job.spec.pop("progress", None)
    store.update_job(job)


def test_counters_in_real_world_lines():
    assert parse_counter(["detection: página 37 de 150 (id abc): 12.3s"]) == {"done": 37, "total": 150, "unit": "pages"}
    assert parse_counter(["Processed 12 of 80 documents"]) == {"done": 12, "total": 80, "unit": "documents"}
    assert parse_counter(["Epoch 3/10 loss=0.21"]) == {"done": 3, "total": 10, "unit": "epochs"}
    assert parse_counter(["progress 12 of 80"]) == {"done": 12, "total": 80, "unit": "steps"}
    assert parse_counter(["page 2 of 9", "page 3 of 9"])["done"] == 3  # the latest line wins


def test_lines_that_are_not_progress():
    assert parse_counter(["aspect ratio 16/9", "saved 2026/10/01", "version 3/2", "date 01/10"]) is None
    assert parse_counter(["torch 2.8.0 loaded", "GPU 0: Tesla T4"]) is None
    assert parse_counter(["step 200 of 150"]) is None  # done > total
    # Nothing is guessed: a library's bar or a bare fraction does not say how far the whole job is.
    assert parse_counter([" 45%|████▌     | 450/1000 [01:02<01:15,  7.2it/s]"]) is None
    assert parse_counter(["Processed prompts:  10%|█  | 60/600 [00:09<01:20]"]) is None
    assert parse_counter(["batch done 37/150"]) is None


def test_heartbeat_lines_drive_progress_and_label(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "ingest_secret", lambda: "k" * 40)
    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    job_id = th.submit_job(EXAMPLE)["job_id"]
    _sent_before_the_contract(store, job_id)
    attempt = store.list_attempts(store.list_shards(job_id)[0].id)[0]
    token = ingest.token_for(attempt.id, "k" * 40)
    th.handle_heartbeat({"attempt_id": attempt.id, "kind": "progress",
                         "lines": ["loading model", "detection: página 30 de 150 (id x): 9s"]}, token)
    job = store.get_job(job_id)
    assert job.progress == 0.2
    assert job.estimate["counters"]["0"] == {"done": 30, "total": 150, "unit": "pages"}
    assert store.metrics[-1]["progress"] == 0.2  # the pace history the ETA is computed from


def test_named_unit_beats_a_later_generic_bar():
    lines = ["página 3 de 300 (detection)", "Fetching 12 files:  67%|██████▋   | 8/12 [00:01<00:00]"]
    assert parse_counter(lines) == {"done": 3, "total": 300, "unit": "pages"}


def test_download_bars_do_not_become_progress_when_the_job_reports_its_own(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "ingest_secret", lambda: "k" * 40)
    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    job_id = th.submit_job(EXAMPLE)["job_id"]
    _sent_before_the_contract(store, job_id)
    job = store.get_job(job_id)
    job.spec["progress_file"] = ".progress"
    store.update_job(job)
    attempt = store.list_attempts(store.list_shards(job_id)[0].id)[0]
    token = ingest.token_for(attempt.id, "k" * 40)
    th.handle_heartbeat({"attempt_id": attempt.id, "kind": "progress",
                         "lines": ["Fetching 927 files:   1%|          | 8/927 [00:00<00:40]"]}, token)
    job = store.get_job(job_id)
    assert job.progress == 0 and not job.estimate.get("counters")
    th.handle_heartbeat({"attempt_id": attempt.id, "kind": "progress", "progress": 0.01,
                         "lines": ["página 3 de 300 (detection, id 1): 40s"]}, token)
    job = store.get_job(job_id)
    assert job.progress == 0.01 and job.estimate["counters"]["0"]["unit"] == "pages"


def test_setup_bars_are_not_the_job_progress():
    assert parse_counter(["Loading safetensors checkpoint shards: 100% Completed | 5/5 [00:11<00:00]"]) is None
    assert parse_counter(["Capturing CUDA graphs (FULL): 100%|██████████| 51/51 [00:01<00:00, 38.00it/s]"]) is None
    assert parse_counter(["Downloading model.safetensors: 100%|██| 12/12 [00:30<00:00]"]) is None


def test_a_running_job_never_shows_100_percent_and_bars_are_not_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "ingest_secret", lambda: "k" * 40)
    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    job_id = th.submit_job(EXAMPLE)["job_id"]
    _sent_before_the_contract(store, job_id)
    attempt = store.list_attempts(store.list_shards(job_id)[0].id)[0]
    token = ingest.token_for(attempt.id, "k" * 40)

    def beat(line):
        th.handle_heartbeat({"attempt_id": attempt.id, "kind": "progress", "lines": [line]}, token)
        return store.get_job(job_id).progress

    assert beat("Warm-up: 100%|██████████| 20/20 [00:11<00:00,  2.35s/it]") == 0  # a bar is not the job
    assert beat("Processed prompts:  50%|█████     | 300/600 [01:00<01:00]") == 0
    assert not store.get_job(job_id).estimate.get("counters")
    assert beat("progress 300 of 600") == 0.5  # what the job itself prints
    assert beat("progress 600 of 600") == 0.99
    assert store.get_job(job_id).status == "running"


# ---- the contract: a job says how it reports progress, and TierHopper reads exactly that -----------------

def _job_folder(tmp_path, yaml_progress, script):
    folder = tmp_path / "job"
    folder.mkdir()
    (folder / "run.py").write_text(script)
    lines = ["name: contract", "project: tests", "entrypoint: python run.py", "gpu: {min_vram_gb: 12}",
             "estimate_hours: 0.1", "outputs: [results/]"]
    if yaml_progress:
        lines.append(yaml_progress)
    (folder / "tierhopper.yaml").write_text("\n".join(lines) + "\n")
    return str(folder)


REPORTING = "from tierhopper_job import Progress\nbar = Progress(total=10)\nbar.add(10)\n"


def test_a_job_that_does_not_say_how_it_reports_progress_is_refused_with_what_to_add(tmp_path):
    import pytest

    from tierhopper.spec import SpecError

    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    with pytest.raises(SpecError) as refused:
        th.submit_job(_job_folder(tmp_path, None, "print('hi')"))
    assert "progress: {unit: prompts}" in str(refused.value) and "progress: none" in str(refused.value)
    assert not store.list_jobs()  # refused before anything is stored or started


def test_a_job_that_promises_to_report_but_never_calls_the_helper_is_refused(tmp_path):
    import pytest

    from tierhopper.spec import SpecError

    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    with pytest.raises(SpecError) as refused:
        th.submit_job(_job_folder(tmp_path, "progress: {unit: prompts}", "print('37/150')"))
    assert "from tierhopper_job import Progress" in str(refused.value) and "prompts" in str(refused.value)
    assert not store.list_jobs()


def test_the_reported_count_is_the_progress_and_library_bars_are_only_the_current_step(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "ingest_secret", lambda: "k" * 40)
    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    job_id = th.submit_job(_job_folder(tmp_path, "progress: {unit: prompts}", REPORTING))["job_id"]
    attempt = store.list_attempts(store.list_shards(job_id)[0].id)[0]
    token = ingest.token_for(attempt.id, "k" * 40)

    def beat(**body):
        th.handle_heartbeat({"attempt_id": attempt.id, "kind": "progress", **body}, token)
        return store.get_job(job_id)

    # A library bar (one stage of several) and a free-text count: neither is the job's progress.
    job = beat(lines=["Processed prompts:  90%|█████████ | 693/768 [38:16<05:05,  4.07s/it]", "page 3 of 9"])
    assert job.progress == 0 and not job.estimate.get("counters")
    assert {k: job.estimate["steps"]["0"][k] for k in ("label", "done", "total")} == \
        {"label": "Processed prompts", "done": 693, "total": 768}
    # What the job reported through tierhopper_job, with the unit it declared.
    job = beat(counter={"done": 282, "total": 1050}, lines=["TIERHOPPER_PROGRESS 282 1050"])
    assert job.estimate["counters"]["0"] == {"done": 282, "total": 1050, "unit": "prompts"}
    assert job.progress == round(282 / 1050, 4)
    assert store.metrics[-1]["progress"] == 282 / 1050  # the pace the time left is computed from
    # The line alone is enough (a runner from before the counter field existed).
    assert beat(lines=["TIERHOPPER_PROGRESS 525 1050"]).progress == 0.5
    # Nonsense is not shown: more done than there is.
    assert beat(counter={"done": 2000, "total": 1050}).estimate["counters"]["0"]["done"] == 525
    assert beat(counter={"done": 1050, "total": 1050}).progress == 0.99  # 100% only when the job has ended
    assert th.list_jobs()["jobs"][0]["count"] == "1050 of 1050 prompts"


def test_a_job_that_declared_no_progress_shows_only_its_current_step(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "ingest_secret", lambda: "k" * 40)
    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    job_id = th.submit_job(_job_folder(tmp_path, "progress: none", "print('hi')"))["job_id"]
    attempt = store.list_attempts(store.list_shards(job_id)[0].id)[0]
    token = ingest.token_for(attempt.id, "k" * 40)
    th.handle_heartbeat({"attempt_id": attempt.id, "kind": "progress",
                         "lines": ["page 30 of 150", "(EngineCore pid=7) Capturing CUDA graphs (PIECEWISE):  "
                                   "49%|████▉     | 25/51 [00:04<00:03,  7.04it/s]"]}, token)
    job = store.get_job(job_id)
    assert job.progress == 0 and not job.estimate.get("counters")
    row = th.list_jobs()["jobs"][0]
    assert row["count"] is None and row["current_step"] == "Capturing CUDA graphs (PIECEWISE) 25 of 51"


def test_readers_take_only_the_exact_formats():
    from tierhopper.progress import parse_report, parse_step

    assert parse_report(["x", "TIERHOPPER_PROGRESS 3 9", "TIERHOPPER_PROGRESS 4 9", "y"]) == {"done": 4, "total": 9}
    assert parse_report(["TIERHOPPER_PROGRESS 10 9"]) is None and parse_report(["TIERHOPPER_PROGRESS 3"]) is None
    assert parse_report(["say TIERHOPPER_PROGRESS 3 9", "progress 3 of 9", "3/9"]) is None
    assert parse_step(["Rendering prompts: 100%|██████████| 94/94 [00:01<00:00, 54.50it/s]"]) == \
        {"label": "Rendering prompts", "done": 94, "total": 94}
    assert parse_step(["progress 3 of 9", "3/9", "ratio: 16/9", "50% done"]) is None


def test_the_helper_counts_the_whole_job_across_stages(capsys):
    import pytest

    from tierhopper.job_helper import Progress, progress

    bar = Progress(total=5, done=1)  # resumed with one unit already done
    seen = [chunk for chunk in bar.chunks(["a", "b", "c"], 2)]  # stage 1
    bar.add()                                                    # stage 2
    assert seen == [["a", "b"], ["c"]]
    assert capsys.readouterr().out.split("\n")[:-1] == [
        "TIERHOPPER_PROGRESS 1 5", "TIERHOPPER_PROGRESS 3 5", "TIERHOPPER_PROGRESS 4 5", "TIERHOPPER_PROGRESS 5 5"]
    with pytest.raises(ValueError):
        progress(1, 0)


def test_every_job_carries_the_current_helper_and_the_check_reads_only_the_jobs_own_files(tmp_path):
    from tierhopper.adapters.base import HELPER_FILE, HELPER_SOURCE, build_package, read_member, reports_progress

    (tmp_path / "run.py").write_text("print('no report here')")
    (tmp_path / HELPER_FILE).write_text("# an old copy kept for local runs")
    package = build_package(tmp_path)
    assert read_member(package, HELPER_FILE) == HELPER_SOURCE.read_text()  # the current one, not the old copy
    assert not reports_progress(package)  # the files TierHopper adds do not count as the job reporting
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "stage.py").write_text("from tierhopper_job import progress")
    assert reports_progress(build_package(tmp_path))

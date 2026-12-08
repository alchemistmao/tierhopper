"""A program that fails on a machine that worked is not moved to another provider: the job is held where it
was, and `retry` sends it back there. A provider that fails to run the job is still left behind."""

from test_service import EXAMPLE, FakeAdapter, make

from tierhopper.adapters.base import AttemptState
from tierhopper.models import AttemptStatus


class ProgramFails(FakeAdapter):
    """The machine ran the job and the runner's last line says its program ended with an error."""

    def poll(self, ref):
        status = self.script.pop(0) if self.script else AttemptStatus.RUNNING
        failed = status == AttemptStatus.FAILED
        return AttemptState(status, gpu_seconds=60 if status.terminal else None, result={},
                            message="gcc: not found\njob ended: error (exit 1, 5s)" if failed else None)


def held_job(tmp_path, script):
    modal = ProgramFails("modal", script, resets_in_days=1)
    kaggle = FakeAdapter("kaggle", [AttemptStatus.SUCCEEDED], resets_in_days=5)
    th, store = make(tmp_path, modal, kaggle)
    job_id = th.submit_job(EXAMPLE)["job_id"]
    return th, store, modal, kaggle, job_id, th.job_status(job_id)


def test_a_program_error_holds_the_job_and_does_not_move_it(tmp_path):
    th, store, modal, kaggle, job_id, status = held_job(tmp_path, [AttemptStatus.FAILED])
    assert status["status"] == "needs_attention"
    assert status["held"]["provider"] == "modal"
    assert status["held"]["last_line"] == "gcc: not found"
    assert kaggle.submitted == 0
    th.tick()  # the scheduler leaves a held job alone
    assert kaggle.submitted == 0 and modal.submitted == 1
    assert [e.type for e in store.list_events(job_id)][-1] == "held"


def test_retry_sends_it_again_to_the_same_provider(tmp_path):
    th, store, modal, kaggle, job_id, _ = held_job(tmp_path, [AttemptStatus.FAILED, AttemptStatus.SUCCEEDED])
    out = th.retry(job_id, channel="mcp")
    assert out["provider"] == "modal" and out["status"] == "running"
    assert modal.submitted == 2 and kaggle.submitted == 0
    status = th.job_status(job_id)
    assert status["status"] == "done"
    assert [s["provider"] for s in status["stops"]] == ["modal", "modal"]
    assert "only" not in store.get_job(job_id).estimate
    retried = [e for e in store.list_events(job_id) if e.type == "retried"]
    assert retried[0].payload == {"channel": "mcp", "provider": "modal"}


def test_a_second_program_error_holds_it_again_instead_of_giving_up(tmp_path):
    th, _, modal, kaggle, job_id, _ = held_job(tmp_path, [AttemptStatus.FAILED, AttemptStatus.FAILED])
    th.retry(job_id)
    assert th.job_status(job_id)["status"] == "needs_attention"
    assert kaggle.submitted == 0


def test_retry_does_nothing_to_a_job_that_is_not_held(tmp_path):
    modal = FakeAdapter("modal", [], resets_in_days=1)
    th, _ = make(tmp_path, modal, FakeAdapter("kaggle", [], resets_in_days=5))
    job_id = th.submit_job(EXAMPLE)["job_id"]
    assert th.retry(job_id)["status"] == "running"
    assert modal.submitted == 1


def test_a_held_job_can_be_stopped_for_good(tmp_path):
    th, _, _, _, job_id, _ = held_job(tmp_path, [AttemptStatus.FAILED])
    assert th.cancel(job_id)["status"] == "cancelled"


def test_the_caller_is_told_what_a_held_job_needs(tmp_path):
    from tierhopper.mcp_server import HELD, status_for_caller

    _, _, _, _, _, status = held_job(tmp_path, [AttemptStatus.FAILED])
    seen = status_for_caller(status)
    assert seen["note"] == HELD and seen["last_line"] == "gcc: not found"


def test_a_run_left_in_a_queue_is_not_described_as_a_machine_taken_back():
    from tierhopper.service import NO_GPU_IN_TIME, paid_reason

    text = paid_reason({"Kaggle": NO_GPU_IN_TIME}, "RunPod", 0.01)
    assert "Kaggle: gave it no machine in time" in text and "taken back" not in text


def test_the_jobs_time_is_a_length_counted_on_its_machine_not_a_clock_time_set_when_it_was_sent(tmp_path):
    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    job_id = th.submit_job(EXAMPLE)["job_id"]
    job, shard = store.get_job(job_id), store.list_shards(job_id)[0]
    attempt = store.list_attempts(shard.id)[0]
    cfg = th._runner_config(job, shard, attempt, store.get_provider(attempt.provider_id), th._spec(job))
    minutes = th._spec(job).timeout_minutes
    assert "deadline_ts" not in cfg
    assert cfg["budget_s"] == int(minutes * 60 - min(15 * 60, minutes * 60 / 4))

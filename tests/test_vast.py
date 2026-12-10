"""Vast.ai adapter: cheapest offer under the approved price, base64 env, destroy at the end, no bid machines."""

import base64
import json

import pytest
from test_service import EXAMPLE

from tierhopper.adapters import vast_adapter as va
from tierhopper.adapters.base import AdapterError, AttemptPlan
from tierhopper.models import AttemptStatus, GpuOffer, ProviderKind, ProviderStatus
from tierhopper.spec import load_spec


class FakeVast:
    def __init__(self, offers, rent_errors=()):
        self.offers, self.rent_errors, self.calls = offers, list(rent_errors), []
        self.instance = {"actual_status": "running"}

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/bundles/":
            return {"offers": self.offers}
        if method == "PUT" and path.startswith("/asks/"):
            if self.rent_errors:
                raise AdapterError(self.rent_errors.pop(0))
            return {"success": True, "new_contract": 777}
        if method == "GET" and path.startswith("/instances/"):
            return {"instances": self.instance}
        if method == "DELETE":
            return {"success": True}
        if path == "/users/current/":
            return {"credit": 12.5}
        raise AssertionError(path)


def _plan(gpu="A40", price=0.48):
    spec, _ = load_spec(EXAMPLE)
    return AttemptPlan(attempt_id="a" * 32, job_id="j", spec=spec, package=b"x", gpu=GpuOffer(
        type=gpu, vram_gb=48, usd_per_hour=price), runner_config={"k": "v&\"'"},
        package_url="https://r2.example/pkg?X-Sig=a&b=c")


def test_rents_the_cheapest_offer_and_never_above_the_approved_price(monkeypatch):
    fake = FakeVast([{"id": 1, "dph_total": 0.50, "gpu_name": "A40"}, {"id": 2, "dph_total": 0.90}])
    monkeypatch.setattr(va, "_call", fake)
    monkeypatch.setattr(va, "_key", lambda: "k")
    ref = va.VastAdapter().submit(_plan())
    assert ref == {"instance_id": 777, "cost_per_hr": 0.50, "gpu_name": "A40"}
    query = fake.calls[0][2]
    assert query["type"] == "ondemand" and query["dph_total"] == {"lte": round(0.48 * 1.2, 3)}
    assert query["verified"] == {"eq": True} and query["gpu_name"] == {"in": ["A40"]}
    assert fake.calls[1][1] == "/asks/1/"


def test_an_offer_taken_meanwhile_moves_to_the_next(monkeypatch):
    fake = FakeVast([{"id": 1, "dph_total": 0.4}, {"id": 2, "dph_total": 0.45}],
                    rent_errors=["Vast.ai PUT failed: HTTP 410 gone"])
    monkeypatch.setattr(va, "_call", fake)
    ref = va.VastAdapter().submit(_plan())
    assert ref["instance_id"] == 777 and ref["cost_per_hr"] == 0.45


def test_no_offer_under_the_price_fails_without_renting(monkeypatch):
    fake = FakeVast([])
    monkeypatch.setattr(va, "_call", fake)
    with pytest.raises(AdapterError, match="no Vast.ai machine"):
        va.VastAdapter().submit(_plan())
    assert not any(c[0] == "PUT" for c in fake.calls)


def test_env_values_survive_any_character():
    plan = _plan()
    flags = va._env(plan).split()
    values = dict(f.split("=", 1) for f in flags if f != "-e")
    assert base64.b64decode(values["TH_PACKAGE_URL_B64"]).decode() == plan.package_url
    assert json.loads(base64.b64decode(values["TH_RUNNER_CONFIG_B64"])) == plan.runner_config
    assert va.start_script(plan).endswith("sleep infinity")


def test_poll_and_cancel(monkeypatch):
    fake = FakeVast([])
    monkeypatch.setattr(va, "_call", fake)
    adapter = va.VastAdapter()
    for status, expected in ((None, AttemptStatus.RUNNING), ("loading", AttemptStatus.RUNNING),
                             ("running", AttemptStatus.RUNNING), ("exited", AttemptStatus.FAILED),
                             ("offline", AttemptStatus.LOST)):
        fake.instance = {"actual_status": status}
        assert adapter.poll({"instance_id": 7}).status == expected
    adapter.cancel({"instance_id": 7})
    assert fake.calls[-1] == ("DELETE", "/instances/7/", None)  # destroyed, not stopped: no disk bill after


def test_paid_routing_takes_the_cheapest_paid_provider(tmp_path):
    from test_service import FakeAdapter, make

    from tierhopper import routing

    th, store = make(tmp_path, FakeAdapter("modal", [], 9), FakeAdapter("kaggle", [], 1))
    providers = []
    for pid in ("runpod", "vast"):
        p = store.get_provider(pid)
        assert p.kind == ProviderKind.PAID
        providers.append(p.model_copy(update={"status": ProviderStatus.ACTIVE}))
    spec, _ = load_spec(EXAMPLE)
    ok, _ = routing.plan_route(spec, providers, {}, allow_paid=True)
    assert [c.provider.id for c in ok][0] == "vast"

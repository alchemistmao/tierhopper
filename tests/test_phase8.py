from types import SimpleNamespace

from test_service import FakeAdapter, make

from tierhopper import discovery

GOOD = {"name": "NovaGPU", "url": "https://novagpu.example/pricing", "summary": "$20 free credit monthly",
        "credit_type": "monthly_usd", "credit_amount": 20, "gpu_types": ["T4"], "free_credit_today": "yes",
        "credit_amount_published": "yes",
        "open_to_anyone": "yes", "nvidia_gpu": "yes", "runs_batch_jobs": "yes", "official_api": "yes",
        "headless_jobs": "yes", "api_docs_url": "https://novagpu.example/docs", "tos_allows_automation": "yes",
        "requires_phone": True, "requires_card": False,
        "community_reports": [{"url": "https://www.reddit.com/r/LocalLLaMA/x", "date": "2026-10-01",
                               "says": "Got the $20 and trained a LoRA on it."}],
        "community_verdict": "works", "problems": "", "confidence": 0.9,
        "evidence_urls": ["https://novagpu.example/pricing"]}


def test_only_fully_confirmed_offers_are_usable():
    known = {"modal", "kaggle"}
    assert discovery.judge(GOOD, known).status == "qualified"
    for key in ("free_credit_today", "credit_amount_published", "open_to_anyone", "nvidia_gpu",
                "runs_batch_jobs", "official_api", "headless_jobs", "tos_allows_automation"):
        assert discovery.judge({**GOOD, key: "no"}, known).status == "rejected", key
        assert discovery.judge({**GOOD, key: "unknown"}, known).status == "unverified", key
    assert discovery.judge({**GOOD, "community_verdict": "problems"}, known).status == "rejected"
    assert discovery.judge({**GOOD, "community_verdict": "none_found"}, known).status == "unverified"
    own_site_only = [{"url": "https://blog.novagpu.example/free", "date": "2026-10-01", "says": "free!"}]
    assert discovery.judge({**GOOD, "community_reports": own_site_only}, known).status == "unverified"
    assert discovery.judge({**GOOD, "confidence": 0.7}, known).status == "unverified"
    assert discovery.judge({**GOOD, "name": "Modal"}, known).status == "known"
    assert discovery.judge({**GOOD, "url": "http://insecure.example"}, known).status == "rejected"
    card = discovery.judge({**GOOD, "problems": "GPUs often busy."}, known).summary
    assert "Catch: GPUs often busy." in card and "People say: Got the $20" in card


def test_a_provider_found_earlier_that_fails_the_recheck_is_disabled(tmp_path):
    from tierhopper.models import ProviderStatus

    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    old = discovery.judge({**GOOD, "name": "OldGPU"}, set())
    store.upsert_provider(discovery.to_provider(old))
    seen = []
    turns = [SimpleNamespace(stop_reason="tool_use", content=[SimpleNamespace(
                 type="tool_use", name="report_offer", id="t1",
                 input={**GOOD, "name": "OldGPU", "open_to_anyone": "no"})]),
             SimpleNamespace(stop_reason="end_turn", content=[])]
    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(
        stream=lambda **k: (seen.append(k["messages"][0]["content"]), FakeStream(turns[len(seen) - 1]))[1])))
    out = discovery.run_discovery(store, client=client)
    assert "RECHECK" in seen[0] and "OldGPU" in seen[0]
    assert all(f["status"] in ("qualified", "needs_review", "rejected") for f in store.findings)  # db check
    assert out["removed"] == ["oldgpu"] and store.get_provider("oldgpu").status == ProviderStatus.DISABLED


class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.message


def test_run_adds_only_qualified_offers_and_sends_a_card(tmp_path):
    turns = [
        SimpleNamespace(stop_reason="pause_turn", content=[SimpleNamespace(type="server_tool_use")]),
        SimpleNamespace(stop_reason="tool_use", content=[
            SimpleNamespace(type="tool_use", name="report_offer", id="t1", input=GOOD),
            SimpleNamespace(type="tool_use", name="report_offer", id="t2",
                            input={**GOOD, "name": "ClickOnlyLab", "headless_jobs": "no"}),
        ]),
        SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="Found 2 offers.")]),
    ]
    requests = []

    def stream(**kwargs):
        requests.append({**kwargs, "messages": list(kwargs["messages"])})  # the loop reuses one list
        return FakeStream(turns[len(requests) - 1])

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    sent = []
    notifier = SimpleNamespace(whatsapp=SimpleNamespace(send=sent.append))
    out = discovery.run_discovery(store, notifier=notifier, client=client)

    assert out["added_to_registry"] == ["novagpu"] and out["summary"] == "Found 2 offers."
    provider = store.get_provider("novagpu")
    assert provider.status == "pending_adapter" and provider.source == "discovery"
    assert [f["status"] for f in store.findings] == ["qualified", "rejected"]
    assert len(sent) == 1 and "NovaGPU" in sent[0] and "verify your phone" in sent[0]
    # both tool results go back in ONE user message; the paused turn is resent without an extra user message
    assert requests[2]["messages"][-1]["role"] == "user" and len(requests[2]["messages"][-1]["content"]) == 2
    assert requests[1]["messages"][-1]["role"] == "assistant"


def test_dry_run_saves_nothing(tmp_path):
    turns = [SimpleNamespace(stop_reason="tool_use", content=[
                 SimpleNamespace(type="tool_use", name="report_offer", id="t1", input=GOOD)]),
             SimpleNamespace(stop_reason="end_turn", content=[])]
    calls = []
    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(
        stream=lambda **k: (calls.append(1), FakeStream(turns[len(calls) - 1]))[1])))
    th, store = make(tmp_path, FakeAdapter("modal", [], 1), FakeAdapter("kaggle", [], 5))
    out = discovery.run_discovery(store, client=client, dry_run=True)
    assert out["findings"][0]["status"] == "qualified" and not store.findings
    assert "novagpu" not in {p.id for p in store.list_providers()}


def test_a_run_settles_open_candidates_skips_rejected_ones_and_says_what_it_cost():
    from types import SimpleNamespace

    from tierhopper import discovery

    findings = [  # newest first
        {"name": "Baseten", "status": "unverified"},
        {"name": "AMD Developer Cloud (AMD AI Developer Program)", "status": "needs_review"},
        {"name": "AMD Developer Cloud (AMD AI Developer Program credits)", "status": "needs_review"},
        {"name": "Thunder Compute", "status": "rejected"},
        {"name": "Kaggle Notebooks", "status": "needs_review"},
    ]
    open_, closed = discovery.earlier(findings, known={"kaggle", "modal"})
    assert open_ == ["Baseten", "AMD Developer Cloud (AMD AI Developer Program)"]  # each provider once
    assert closed == ["Thunder Compute"]

    usage: dict = {}
    discovery.add_usage(usage, SimpleNamespace(input_tokens=1_000_000, output_tokens=100_000,
                                               cache_creation_input_tokens=0, cache_read_input_tokens=0,
                                               server_tool_use=SimpleNamespace(web_search_requests=12,
                                                                               web_fetch_requests=5)))
    discovery.add_usage(usage, None)
    assert usage["web_search_requests"] == 12 and usage["web_fetch_requests"] == 5
    assert discovery.token_cost_usd(usage, "claude-opus-5-5") == 6.0  # 1M in x $4 + 0.1M out x $20

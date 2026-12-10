"""Weekly discovery of free GPU tiers and credit programs (Claude API, direct tool use).

Claude researches with the server-side web search/fetch tools and reports each candidate through the
strict `report_offer` tool. The model only *reports*; whether an offer is usable is decided here in code,
and only usable offers are ever shown. An offer is usable only when ALL of this was confirmed:
  - free GPU credit exists today, read on the provider's own page (not expired, not a rumour);
  - that page states how much: an amount in money or GPU-hours. Without it the balance cannot be followed;
  - any individual developer can get it (no student e-mail, country, event coupon, invite or sales gate);
  - the GPUs are NVIDIA (jobs are CUDA: PyTorch, vLLM);
  - an arbitrary script or container can run for an hour or more (not a demo endpoint or minutes a day);
  - an official API/SDK/CLI starts that job without a browser, and the terms allow automated use;
  - independent people (Reddit, HN, GitHub, blogs) report recently that they got the credit and used it,
    and no recent report says it is gone or does not work;
  - one account per person is enough; nothing needs bypassing CAPTCHA or phone verification.
Anything not confirmed is not shown. Undecided candidates are researched again next week; offers that
fail stay recorded so they are not researched from scratch. A provider found earlier that no longer
passes is disabled.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from tierhopper import credentials
from tierhopper.models import CreditModel, Provider, ProviderKind, ProviderStatus, Requirements, now
from tierhopper.redact import redact

MODEL = "claude-opus-5-5"
CONFIDENCE_BAR = 0.8
MAX_CONTINUATIONS = 10

CURATED_SOURCES = [
    "https://github.com/zszazi/Deep-learning-in-cloud",
    "https://github.com/ripienaar/free-for-dev",
    "https://www.reddit.com/r/LocalLLaMA/",
    "https://www.reddit.com/r/MachineLearning/",
    "https://news.ycombinator.com/",
]

SYSTEM = """You research free GPU compute for TierHopper, which runs batch GPU jobs (CUDA: PyTorch, vLLM,
training and batch inference of an hour or more) through each provider's OFFICIAL API, with one account
per provider created by its owner. The owner wants ONLY offers he can really use. Your job is a complete
investigation, not a list of leads.

For every candidate, find out, and answer each field "yes" or "no" from what you read:
1. free_credit_today: the provider's own pricing/billing/docs page says, today, that free GPU credit or
   free GPU time is given without paying. Expired promotions and third-party claims do not count.
2. credit_amount_published: the provider's own page states HOW MUCH is free, as an amount of money or
   GPU-hours (per month, week or once). "no" when it only says "free credits" without the amount, when
   the amount is shown only inside the account, or when it comes only from third parties.
3. open_to_anyone: any individual developer, anywhere, can get it by signing up. "no" if it needs a
   student/.edu e-mail, a given country, a hackathon or event coupon, an invite, a startup/sales approval,
   points earned in a program, or a manual application that may be refused.
4. nvidia_gpu: the free credit runs on NVIDIA GPUs (CUDA). AMD/ROCm, TPU-only or CPU-only is "no".
5. runs_batch_jobs: the free credit can run an arbitrary script or container for at least one hour.
   "no" for demo endpoints, fixed model APIs, notebooks that only run in a browser tab, or quotas of
   minutes per day.
6. official_api and headless_jobs: the provider's own API/SDK/CLI documentation shows how to start such a
   job without a browser. Open the docs.
7. tos_allows_automation: read the terms. "no" if they forbid scripted or automated use.
8. Community: search Reddit, Hacker News, GitHub issues/discussions, forums and blogs for what people say
   about this free credit. Put in `community_reports` the independent posts you actually read (not the
   provider's own site), newest first, with their date and what they say. `community_verdict` is "works"
   when recent reports (about the last 12 months) say people got the credit and used it, "problems" when
   recent reports say the credit is gone, is not granted, accounts get banned, or GPUs are never
   available, and "none_found" when you found no independent report.
9. requires_phone, requires_card: what sign-up asks for.

Say "unknown" only when a page could not be reached at all, and then say which in `problems`. A field you
did not check is not "yes". Put every URL you read in `evidence_urls`. `confidence` (0-1) is how sure you
are that the owner can sign up today and run a CUDA job on the free credit exactly as described.

Write `summary` for a non-developer in plain English: what is free (amount, GPU, how long it lasts) and
how to get it. Write `problems` the same way: any catch or complaint you found, or "" if none.

The user's message lists providers to RECHECK (found earlier, still to be confirmed or still shown):
investigate each of them again in full and report each. It also lists UNRESOLVED candidates from earlier
runs: settle those. Then look for new ones in the curated sources and in recent announcements.

Do not report providers in the already-known list, or in the already-rejected list unless the offer
clearly changed. Fewer offers fully investigated beat many half checked. When done, reply with one short
sentence summarising the run."""

TRI = {"type": "string", "enum": ["yes", "no", "unknown"]}

REPORT_TOOL = {
    "name": "report_offer",
    "description": "Report one fully investigated free-GPU offer.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Provider name, short (e.g. 'Baseten')"},
            "url": {"type": "string", "description": "Official page that states the free credit"},
            "summary": {"type": "string", "description": "Plain English: what is free and how to get it"},
            "credit_type": {"type": "string", "enum": ["monthly_usd", "weekly_hours", "one_time_usd", "other"]},
            "credit_amount": {"type": "number", "description": "USD or GPU-hours per period; 0 if unknown"},
            "gpu_types": {"type": "array", "items": {"type": "string"}},
            "free_credit_today": TRI,
            "credit_amount_published": TRI,
            "open_to_anyone": TRI,
            "nvidia_gpu": TRI,
            "runs_batch_jobs": TRI,
            "official_api": TRI,
            "headless_jobs": TRI,
            "api_docs_url": {"type": "string", "description": "API/SDK docs URL, or empty"},
            "tos_allows_automation": TRI,
            "requires_phone": {"type": "boolean"},
            "requires_card": {"type": "boolean"},
            "community_reports": {"type": "array", "items": {
                "type": "object",
                "properties": {"url": {"type": "string"}, "date": {"type": "string"}, "says": {"type": "string"}},
                "required": ["url", "date", "says"], "additionalProperties": False}},
            "community_verdict": {"type": "string", "enum": ["works", "problems", "none_found"]},
            "problems": {"type": "string", "description": "Plain English: catches or complaints, or empty"},
            "confidence": {"type": "number"},
            "evidence_urls": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["name", "url", "summary", "credit_type", "credit_amount", "gpu_types", "free_credit_today",
                     "credit_amount_published",
                     "open_to_anyone", "nvidia_gpu", "runs_batch_jobs", "official_api", "headless_jobs",
                     "api_docs_url", "tos_allows_automation", "requires_phone", "requires_card",
                     "community_reports", "community_verdict", "problems", "confidence", "evidence_urls"],
        "additionalProperties": False,
    },
}

# Each check, in the order they are tried, with the reason recorded when it fails.
CHECKS = [
    ("free_credit_today", "no free GPU credit confirmed on the provider's own page"),
    ("credit_amount_published", "the provider does not publish how much credit is free"),
    ("open_to_anyone", "not open to any individual (student, country, event, invite or approval only)"),
    ("nvidia_gpu", "no NVIDIA GPUs on the free credit"),
    ("runs_batch_jobs", "the free credit cannot run a batch job of an hour or more"),
    ("official_api", "no official API"),
    ("headless_jobs", "no official way to start a GPU job without a browser"),
    ("tos_allows_automation", "terms of use forbid automated use"),
]


@dataclass
class Finding:
    name: str
    url: str
    summary: str
    confidence: float
    official_api: bool
    headless: bool
    tos_ok: bool | None
    status: str  # qualified | rejected | unverified | known
    reason: str
    raw: dict[str, Any] = field(default_factory=dict)
    provider_id: str | None = None


STORED = {"unverified": "needs_review"}  # discovery_findings.status check: qualified | needs_review | rejected


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "provider"


def _independent(reports: list[dict], provider_url: str) -> list[dict]:
    """Community reports that are not on the provider's own site."""
    own = (urlparse(provider_url).hostname or "").removeprefix("www.").split(".")[-2:]
    out = []
    for r in reports or []:
        host = (urlparse(str(r.get("url", ""))).hostname or "").removeprefix("www.")
        if host and host.split(".")[-2:] != own and str(r.get("url", "")).startswith("https://"):
            out.append(r)
    return out


def describe(offer: dict[str, Any]) -> str:
    """What the owner reads on the card: what is free, the catch, and what people say."""
    parts = [str(offer.get("summary", "")).strip()]
    if str(offer.get("problems", "")).strip():
        parts.append("Catch: " + str(offer["problems"]).strip())
    says = [str(r.get("says", "")).strip() for r in _independent(offer.get("community_reports") or [],
                                                                     str(offer.get("url", "")))[:2]]
    if any(says):
        parts.append("People say: " + " / ".join(s for s in says if s))
    return redact(" ".join(p for p in parts if p))[:900]


def judge(offer: dict[str, Any], known: set[str]) -> Finding:
    """Decide in code whether one reported offer is usable. Only `qualified` is ever shown."""
    name = str(offer.get("name", "")).strip()
    confidence = max(0.0, min(1.0, float(offer.get("confidence") or 0)))
    url = str(offer.get("url", ""))
    yes = lambda k: offer.get(k) == "yes"  # noqa: E731
    tos = {"yes": True, "no": False}.get(str(offer.get("tos_allows_automation")))
    base = dict(name=name, url=url, summary=describe(offer), official_api=yes("official_api"),
                headless=yes("headless_jobs"), tos_ok=tos, raw=offer)
    sid = slug(name)
    if sid in known or any(k in sid or sid in k for k in known if len(k) > 3):
        return Finding(**base, confidence=confidence, status="known", reason="already in the registry")
    if not url.startswith("https://"):
        return Finding(**base, confidence=confidence, status="rejected", reason="no official https URL")
    for key, why in CHECKS:
        if offer.get(key) == "no":
            return Finding(**base, confidence=confidence, status="rejected", reason=why)
    if offer.get("community_verdict") == "problems":
        return Finding(**base, confidence=confidence, status="rejected",
                       reason="recent reports say the free credit does not work as described")
    for key, why in CHECKS:
        if not yes(key):  # unknown: research again next week, never show it
            return Finding(**base, confidence=confidence, status="unverified", reason="not confirmed: " + why)
    if offer.get("community_verdict") != "works" or not _independent(offer.get("community_reports") or [], url):
        return Finding(**base, confidence=confidence, status="unverified",
                       reason="no independent report that people got the credit and used it")
    if not offer.get("evidence_urls") or confidence < CONFIDENCE_BAR:
        return Finding(**base, confidence=confidence, status="unverified", reason="low confidence")
    return Finding(**base, confidence=confidence, status="qualified", reason="usable: confirmed and used by others",
                   provider_id=sid)


def to_provider(f: Finding) -> Provider:
    o = f.raw
    credit_type = o.get("credit_type") if o.get("credit_type") != "other" else "one_time_usd"
    return Provider(
        id=f.provider_id or slug(f.name), name=f.name, kind=ProviderKind.CREDIT_PROGRAM,
        status=ProviderStatus.PENDING_ADAPTER, adapter=None, signup_url=f.url,
        api_key_url=o.get("api_docs_url") or None,
        requirements=Requirements(phone=bool(o.get("requires_phone")), card=bool(o.get("requires_card")),
                                  notes=f.summary),
        credit_model=CreditModel(type=credit_type, amount=float(o.get("credit_amount") or 0),
                                 notes="Found by weekly discovery."),
        gpu_catalog=[], source="discovery", confidence=f.confidence, notes=f.reason, updated_at=now(),
    )


# USD per million tokens (input, output, cache read); cache writes cost 1.25x input. From the Claude pricing table.
PRICES = {"claude-opus-5-5": (4.00, 20.00, 0.20)}


def add_usage(total: dict[str, float], usage: Any) -> None:
    """Add one response's usage to the run's total (tokens, web searches, web fetches)."""
    for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        total[key] = total.get(key, 0) + (getattr(usage, key, None) or 0)
    tools = getattr(usage, "server_tool_use", None)
    for key in ("web_search_requests", "web_fetch_requests"):
        total[key] = total.get(key, 0) + (getattr(tools, key, None) or 0 if tools is not None else 0)


def token_cost_usd(usage: dict[str, float], model: str = "") -> float | None:
    """What the tokens of a run cost. Web searches are billed apart, per request: see `web_search_requests`."""
    price = PRICES.get(model or MODEL)
    if price is None:
        return None
    inp, out, read = price
    return round((usage.get("input_tokens", 0) * inp + usage.get("output_tokens", 0) * out
                  + usage.get("cache_creation_input_tokens", 0) * inp * 1.25
                  + usage.get("cache_read_input_tokens", 0) * read) / 1_000_000, 4)


def research(known_names: list[str], client: Any = None, max_searches: int = 30,
             unresolved: list[str] | None = None, rejected: list[str] | None = None,
             recheck: list[str] | None = None,
             usage: dict[str, float] | None = None) -> tuple[list[dict], str]:
    """Run the research loop. Returns (reported offers, final one-line summary). `usage` is filled in place."""
    usage = usage if usage is not None else {}
    import anthropic

    client = client or anthropic.Anthropic(api_key=credentials.get_secret("anthropic", "api_key"),
                                           timeout=600.0, max_retries=2)
    tools = [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches},
        # A page is read for a few facts (free tier, API, terms): cap what each one adds to the context.
        {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": max_searches, "max_content_tokens": 6000},
        REPORT_TOOL,
    ]
    user = ("Already known (skip these): " + ", ".join(known_names) + ".\n"
            + ("RECHECK (found earlier; investigate again in full and report each): " + ", ".join(recheck)
               + ".\n" if recheck else "")
            + ("UNRESOLVED from earlier runs (settle these first: read their API docs and terms, then report "
               "them again): " + ", ".join(unresolved) + ".\n" if unresolved else "")
            + ("Already rejected (skip unless the offer changed): " + ", ".join(rejected) + ".\n"
               if rejected else "")
            + "Curated sources to check first:\n" + "\n".join(f"- {u}" for u in CURATED_SOURCES) + "\n"
            f"Today is {now().date().isoformat()}. Report up to 8 offers, each fully investigated.")
    messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
    offers: list[dict] = []
    summary = ""
    for _ in range(MAX_CONTINUATIONS):
        with client.beta.messages.stream(
            model=MODEL, max_tokens=16000, system=SYSTEM, tools=tools, messages=messages,
            cache_control={"type": "ephemeral"},  # a continued run re-reads its own history at the cached price
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        ) as stream:
            response = stream.get_final_message()
        add_usage(usage, getattr(response, "usage", None))
        if response.stop_reason == "refusal":
            return offers, "The research request was declined."
        messages.append({"role": "assistant", "content": response.content})
        results = []
        for block in response.content:
            if block.type == "tool_use" and block.name == "report_offer":
                offers.append(dict(block.input))
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": "recorded"})
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        summary = text or summary
        if response.stop_reason == "tool_use" and results:
            messages.append({"role": "user", "content": results})  # all results in one message
            continue
        if response.stop_reason == "pause_turn":
            continue  # server-tool loop paused: resend as-is, the API resumes
        break
    return offers, summary


def earlier(findings: list[dict], known: set[str]) -> tuple[list[str], list[str]]:
    """From earlier runs: names still waiting for an answer, and names already turned down. One entry per
    provider (its latest verdict), so the same candidate is not researched from scratch every day."""
    latest: dict[str, dict] = {}
    for f in findings:  # newest first
        sid = slug(str(f.get("name", "")))[:18]
        if sid and sid not in latest:
            latest[sid] = f
    open_, closed = [], []
    for sid, f in latest.items():
        if any(k in sid or sid in k for k in known if len(k) > 3):
            continue
        status = f.get("status")
        bucket = open_ if status in ("unverified", "needs_review") else closed if status == "rejected" else []
        bucket.append(str(f.get("name")))
    return open_[:8], closed[:30]


def run_discovery(store: Any, notifier: Any = None, client: Any = None, dry_run: bool = False) -> dict[str, Any]:
    providers = store.list_providers()
    # Found by an earlier run and not connected yet: they must pass again to stay shown.
    found_before = [p for p in providers if p.source == "discovery" and p.status != ProviderStatus.ACTIVE]
    connected = [p for p in providers if p not in found_before]
    known = {p.id for p in connected} | {slug(p.name) for p in connected} | {"colab", "google-colab"}
    unresolved, rejected = earlier(store.list_findings(limit=200), known | {p.id for p in found_before})
    usage: dict[str, float] = {}
    offers, summary = research(sorted({p.name for p in connected} | {"Google Colab"}), client=client,
                               unresolved=unresolved, rejected=rejected,
                               recheck=[p.name for p in found_before], usage=usage)
    findings = [judge(o, known) for o in offers]
    added, still, errors = [], set(), []
    for f in findings:
        if f.status == "known":
            continue
        if f.status == "qualified":
            still.add(f.provider_id)
        if not dry_run:
            if f.status == "qualified":
                provider = store.upsert_provider(to_provider(f))
                added.append(provider.id)
                if notifier is not None and getattr(notifier, "whatsapp", None):
                    from tierhopper.notify import integration_card

                    notifier.whatsapp.send(integration_card(provider) +
                                           "\n(New: TierHopper still needs an adapter for this one.)")
            # The table allows qualified | needs_review | rejected: "unverified" is stored as needs_review.
            # One finding that cannot be saved must not lose the rest of a paid research run.
            try:
                store.add_finding({"name": f.name, "url": f.url, "summary": f.summary, "confidence": f.confidence,
                                   "official_api": f.official_api, "headless": f.headless, "tos_ok": f.tos_ok,
                                   "status": STORED.get(f.status, f.status), "reason": f.reason,
                                   "provider_id": f.provider_id})
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{f.name}: {type(exc).__name__}")
    # A provider found earlier that did not pass again is no longer shown.
    removed = [p.id for p in found_before if p.status != ProviderStatus.DISABLED
               and not any(p.id == q or slug(p.name)[:18] == q[:18] for q in still)]
    if not dry_run:
        for pid in removed:
            p = store.get_provider(pid)
            p.status = ProviderStatus.DISABLED
            p.notes = "did not pass the latest discovery check"
            store.upsert_provider(p)
    return {"summary": summary, "reported": len(offers), "added_to_registry": added, "removed": removed,
            "save_errors": errors, "offers": offers,
            "settled_from_earlier": [f.name for f in findings if f.status in ("qualified", "rejected")
                                     and any(slug(f.name)[:18] == slug(u)[:18] for u in unresolved)],
            "usage": usage, "token_cost_usd": token_cost_usd(usage),
            "findings": [{"name": f.name, "status": f.status, "confidence": round(f.confidence, 2),
                          "reason": f.reason, "url": f.url} for f in findings]}

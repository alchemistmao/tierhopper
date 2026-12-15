"""TierHopper's HTTPS endpoints, the same wherever the service is hosted.

    POST /ingest                    runner heartbeats, authenticated by per-attempt HMAC tokens
    GET  /action                    WhatsApp action links: confirmation page only
    POST /action                    performs the confirmed action
    POST /api/jobs/{id}/{action}    the dashboard's buttons, authenticated by the dashboard secret
    POST /api/command               the dashboard's natural-language palette (never changes state)
    POST /api/dispatch              a process handed a job over: the scheduler passes now
    GET  /health                    is the service up, and when did the scheduler last pass

Handlers are plain functions on purpose: FastAPI runs them in its thread pool, so a slow provider call in one
request never stalls the others.
"""

from collections.abc import Callable
from typing import Any

from fastapi import Body, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse


def service():
    from tierhopper import notify
    from tierhopper.service import TierHopper
    from tierhopper.store import open_store

    store = open_store()
    return TierHopper(store, notifier=notify.Notifier(store))


def build_api(make_service: Callable[[], Any] = service, health: Callable[[], dict] | None = None,
              wake: Callable[[], None] | None = None):
    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def bearer(request: Request) -> str:
        return request.headers.get("authorization", "").removeprefix("Bearer ").strip()

    def authorized(request: Request) -> bool:
        import hmac

        from tierhopper import credentials

        expected = credentials.get_secret("control", "dashboard_secret") or ""
        return bool(expected) and hmac.compare_digest(bearer(request), expected)

    @api.get("/health")
    def healthcheck() -> dict:
        return {"ok": True, **(health() if health else {})}

    @api.post("/api/dispatch")
    def dispatch(request: Request) -> Any:
        """A TierHopper process handed a job over: the scheduler decides and starts it now."""
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if wake:
            wake()
        return {"ok": True}

    @api.post("/ingest")
    def ingest(request: Request, body: dict = Body(...)) -> dict:  # noqa: B008 - FastAPI's way to read a body
        return make_service().handle_heartbeat(body, bearer(request))

    @api.get("/action", response_class=HTMLResponse)
    def action_get(t: str = "") -> HTMLResponse:
        code, html = make_service().handle_action(t, "GET")
        return HTMLResponse(html, status_code=code, headers={"Cache-Control": "no-store"})

    @api.post("/action", response_class=HTMLResponse)
    def action_post(t: str = Form("")) -> HTMLResponse:
        code, html = make_service().handle_action(t, "POST")
        return HTMLResponse(html, status_code=code, headers={"Cache-Control": "no-store"})

    @api.post("/api/jobs/{job_id}/{action}")
    def dashboard_action(job_id: str, action: str, request: Request,
                         args: Any = Body(None)):  # noqa: B008 - the body is optional
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return make_service().dashboard_action(job_id, action, args if isinstance(args, dict) else {})

    @api.post("/api/command")
    def command(request: Request, body: Any = Body(None)):  # noqa: B008
        """Natural-language palette: returns a proposed action or an answer. Never changes state."""
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        from tierhopper import command as nl

        if not nl.configured():
            return {"kind": "answer",
                    "text": "Natural language is off: add a Claude API key with `tierhopper config anthropic`."}
        text = str((body if isinstance(body, dict) else {}).get("text", "")).strip()
        if not text:
            return {"kind": "answer", "text": "Type what you want to do."}
        return nl.plan_command(text, make_service().command_snapshot())

    return api

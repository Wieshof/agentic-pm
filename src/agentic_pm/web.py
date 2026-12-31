"""Web control plane v0: approval pages and webhook endpoint.

* GET  /approve?t=…   shows the proposed change (never changes anything, so mail
                      scanners that pre-fetch links can't approve by accident)
* POST /approve       approve or decline (the signed token is the permission)
* POST /webhooks/github  verified with AGENT_PM_GITHUB_WEBHOOK_SECRET, then the
                      webhook gate (self-trigger protection, de-duplication)
* POST /webhooks/<source>  the same per source with several trackers (ADR-0006),
                      verified with AGENT_PM_<SOURCE>_WEBHOOK_SECRET
* GET  /healthz
"""

from __future__ import annotations

import html
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, cast
from urllib.parse import parse_qs, urlparse

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from agentic_pm import i18n, records
from agentic_pm.actions import Guard
from agentic_pm.adapters._text import format_hours
from agentic_pm.adapters.base import Task
from agentic_pm.approvals import ActionApproval, ExpiredToken, InvalidToken, PlanApproval
from agentic_pm.messages import describe_patch
from agentic_pm.plans import plan_groups, read_draft

log = logging.getLogger(__name__)

HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    # The pages need inline styles only: no scripts, no frames, forms post back here.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}
MAX_BODY = 1024 * 1024  # webhooks and the approval form are far smaller


class BodyTooLarge(ValueError):
    pass


async def read_body(request: Request, limit: int = MAX_BODY) -> bytes:
    """The request body, refused beyond `limit` bytes before it is all in memory."""
    if int(request.headers.get("content-length") or 0) > limit:
        raise BodyTooLarge
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise BodyTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


def _t(lang: str) -> i18n.Texts:
    return i18n.texts("web", lang)


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>"
        "body{font-family:system-ui,sans-serif;max-width:560px;margin:40px auto;padding:0 16px;"
        "line-height:1.5;color:#1f2933}button{font-size:1rem;padding:10px 18px;margin:8px 8px 0 0;"
        "border-radius:8px;border:1px solid #cbd2d9;background:#f5f7fa;cursor:pointer}"
        ".card{background:#f4f7fb;border-radius:10px;padding:16px}</style></head>"
        f"<body>{body}</body></html>"
    )
    return HTMLResponse(doc, status_code=status, headers=HEADERS)


WebhookHandler = Callable[[str, dict[str, Any], str | None], Awaitable[Any]]


class GiteaWebhookHandler(Protocol):
    async def __call__(
        self,
        event: str,
        body: bytes,
        delivery_id: str | None,
        *,
        secret: str,
        signature_header: str | None,
    ) -> Any: ...


def safe_url(url: str | None) -> bool:
    """Only plain http(s) links are rendered: a tracker URL is untrusted data
    (e.g. a spreadsheet cell), and `javascript:` would run on the approval page."""
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def create_app(
    guard: Guard,
    *,
    webhook_secret: str | None = None,
    on_github_webhook: WebhookHandler | None = None,
    gitea_webhook_secret: str | None = None,
    on_gitea_webhook: GiteaWebhookHandler | None = None,
    source_webhooks: dict[str, tuple[str, str | None, WebhookHandler | GiteaWebhookHandler]]
    | None = None,
) -> Starlette:
    """`source_webhooks`: source key -> (tracker kind "github" | "gitea", secret, handler)."""
    cfg = guard.cfg

    async def healthz(_: Request) -> Response:
        return JSONResponse({"ok": True})

    async def show(request: Request) -> Response:
        token = request.query_params.get("t", "")
        try:
            any_req = guard.signer.verify_any(token) if guard.signer else None
        except ExpiredToken:
            return _page("agent-pm", f"<p>{_t('en')['expired']}</p>", 410)
        except InvalidToken:
            return _page("agent-pm", f"<p>{_t('en')['invalid']}</p>", 400)
        if any_req is None:
            return _page("agent-pm", "<p>Approvals are not configured.</p>", 503)
        if isinstance(any_req, PlanApproval):
            return await show_plan(token, any_req)
        if isinstance(any_req, ActionApproval):
            return show_action(token, any_req)
        req = any_req
        lang = cfg.language_of(req.approver)
        t = _t(lang)
        try:
            task = await guard.adapter.get_task(req.ref)
        except Exception:
            return _page(t["title"], f"<p>{t['error']}</p>", 502)
        change, _ = describe_patch(task, req.patch, lang)
        label = f"#{task.ref.id} {task.title}"
        if safe_url(task.url):
            label = f"<a href='{html.escape(str(task.url))}'>{html.escape(label)}</a>"
        else:
            label = html.escape(label)
        actor = cfg.display_name(req.actor) if req.actor in cfg.people else req.actor
        body = (
            f"<h2>{t['title']}, {html.escape(cfg.display_name(req.approver))} 👋</h2>"
            f"<div class='card'><p>"
            + t["intro"].format(actor=html.escape(actor), change=html.escape(change), task=label)
            + f"</p><p><strong>{t['why']}:</strong> {html.escape(req.reason)}</p></div>"
            "<form method='post' action='approve'>"
            f"<input type='hidden' name='t' value='{html.escape(token)}'>"
            f"<button name='decision' value='approve'>{t['approve']}</button>"
            f"<button name='decision' value='decline'>{t['decline']}</button></form>"
        )
        return _page(t["title"], body)

    def _task_label(task: Task) -> str:
        label = f"{task.ref.label} {task.title}"
        if safe_url(task.url):
            return f"<a href='{html.escape(str(task.url))}'>{html.escape(label)}</a>"
        return html.escape(label)

    def _buttons(token: str, t: i18n.Texts) -> str:
        return (
            "<form method='post' action='approve'>"
            f"<input type='hidden' name='t' value='{html.escape(token)}'>"
            f"<button name='decision' value='approve'>{t['approve']}</button>"
            f"<button name='decision' value='decline'>{t['decline']}</button></form>"
        )

    def show_action(token: str, req: ActionApproval) -> Response:
        lang = cfg.language_of(req.approver)
        t, m = _t(lang), i18n.texts("meeting", lang)
        actor = cfg.display_name(req.actor) if req.actor in cfg.people else req.actor
        due = i18n.friendly_date(req.due, lang) if req.due else m["no_due"]
        return _page(
            t["title"],
            f"<h2>{t['title']}, {html.escape(cfg.display_name(req.approver))} 👋</h2>"
            f"<div class='card'><p>{t['action_intro'].format(actor=html.escape(actor))}</p>"
            f"<p><strong>{html.escape(html.unescape(req.title))}"
            f"</strong><br>{html.escape(due)}</p></div>" + _buttons(token, t),
        )

    async def show_plan(token: str, req: PlanApproval) -> Response:
        lang = cfg.language_of(req.approver)
        t = _t(lang)
        try:
            draft = await guard.adapter.get_task(req.ref)
        except Exception:
            return _page(t["title"], f"<p>{t['error']}</p>", 502)
        plan = read_draft(draft.description)
        pt = i18n.texts("plan", lang)
        actor = cfg.display_name(req.actor) if req.actor in cfg.people else req.actor
        intro = t["plan_intro"].format(actor=html.escape(actor), task=_task_label(draft))
        parts = [
            f"<h2>{t['title']}, {html.escape(cfg.display_name(req.approver))} 👋</h2>",
            f"<div class='card'><p>{intro}</p>",
        ]
        if plan is None:
            parts.append(f"<p>{t['unreadable']}</p></div>")
            return _page(t["title"], "".join(parts))
        if plan.digest() != req.digest:
            parts.append(f"<p><strong>{t['plan_changed_note']}</strong></p>")
        parts.append(f"<p><strong>{pt['goal']}:</strong> {html.escape(plan.goal)}</p>")
        if impact := records.read_block(draft.description).get("impact"):
            parts.append(f"<p>{html.escape(str(impact))}</p>")  # change requests
        for group, items in plan_groups(plan, pt["other_items"]):
            parts.append(f"<h3>{html.escape(group)}</h3><ul>" if group else "<ul>")
            for item in items:
                bits = [html.escape(item.title)]
                if item.owner:
                    bits.append(
                        html.escape(
                            cfg.display_name(item.owner) if item.owner in cfg.people else item.owner
                        )
                    )
                if item.estimate_hours:
                    bits.append(format_hours(item.estimate_hours))
                if item.due:
                    bits.append(item.due.isoformat())
                parts.append(f"<li>{' · '.join(bits)}</li>")
            parts.append("</ul>")
        if plan.questions:
            parts.append(f"<h3>{html.escape(pt['questions'])}</h3><ul>")
            parts += [f"<li>{html.escape(q)}</li>" for q in plan.questions]
            parts.append("</ul>")
        parts.append(f"<p><strong>{t['why']}:</strong> {html.escape(req.reason)}</p></div>")
        parts.append(_buttons(token, t))
        return _page(t["title"], "".join(parts))

    async def decide(request: Request) -> Response:
        if guard.signer is None:
            return _page("agent-pm", "<p>Approvals are not configured.</p>", 503)
        try:
            form = parse_qs((await read_body(request, 16 * 1024)).decode("utf-8", "replace"))
        except BodyTooLarge:
            return _page("agent-pm", f"<p>{_t('en')['invalid']}</p>", 413)
        token = (form.get("t") or [""])[0]
        decision = (form.get("decision") or [""])[0]
        if decision not in ("approve", "decline"):
            return _page("agent-pm", f"<p>{_t('en')['invalid']}</p>", 400)
        try:  # check the link before anything changes, never after
            req = guard.signer.verify_any(token)
        except ExpiredToken:
            return _page("agent-pm", f"<p>{_t('en')['expired']}</p>", 410)
        except InvalidToken:
            return _page("agent-pm", f"<p>{_t('en')['invalid']}</p>", 400)
        t = _t(cfg.language_of(req.approver))
        decide_fn = (
            guard.decide_plan
            if isinstance(req, PlanApproval)
            else guard.decide_action
            if isinstance(req, ActionApproval)
            else guard.decide
        )
        try:
            outcome = await decide_fn(token, approve=decision == "approve")
        except ExpiredToken:  # ran out in the moment between both checks
            return _page("agent-pm", f"<p>{_t('en')['expired']}</p>", 410)
        except Exception:
            log.exception("approval could not be applied")
            return _page(t["title"], f"<p>{t['error']}</p>", 502)
        name = cfg.display_name(req.approver)
        return _page(t["title"], f"<h2>{t[outcome.status].format(name=html.escape(name))}</h2>")

    def github_hook(secret: str | None, handler: WebhookHandler | None) -> Any:
        async def hook(request: Request) -> Response:
            from agentic_pm.adapters.github import verify_signature

            if not secret or handler is None:
                return JSONResponse({"error": "webhooks not configured"}, status_code=503)
            try:
                body = await read_body(request)
            except BodyTooLarge:
                return JSONResponse({"error": "too large"}, status_code=413)
            if not verify_signature(secret, body, request.headers.get("x-hub-signature-256")):
                return JSONResponse({"error": "bad signature"}, status_code=401)
            try:
                payload = json.loads(body)
            except ValueError:
                return JSONResponse({"error": "invalid json"}, status_code=400)
            event = request.headers.get("x-github-event", "")
            result = await handler(event, payload, request.headers.get("x-github-delivery"))
            return JSONResponse({"accepted": result is not None}, status_code=202)

        return hook

    def gitea_hook(secret: str | None, handler: GiteaWebhookHandler | None) -> Any:
        async def hook(request: Request) -> Response:
            from agentic_pm.adapters.gitea import verify_signature as verify_gitea

            if not secret or handler is None:
                return JSONResponse({"error": "webhooks not configured"}, status_code=503)
            try:
                body = await read_body(request)
            except BodyTooLarge:
                return JSONResponse({"error": "too large"}, status_code=413)
            signature = request.headers.get("x-gitea-signature") or request.headers.get(
                "x-forgejo-signature"
            )
            if not verify_gitea(secret, body, signature):
                return JSONResponse({"error": "bad signature"}, status_code=401)
            try:
                json.loads(body)
            except ValueError:
                return JSONResponse({"error": "invalid json"}, status_code=400)
            event = request.headers.get("x-gitea-event") or request.headers.get(
                "x-forgejo-event", ""
            )
            delivery = request.headers.get("x-gitea-delivery") or request.headers.get(
                "x-forgejo-delivery"
            )
            result = await handler(event, body, delivery, secret=secret, signature_header=signature)
            return JSONResponse({"accepted": result is not None}, status_code=202)

        return hook

    per_source = [
        Route(
            f"/webhooks/{key}",
            (
                gitea_hook(secret, cast(GiteaWebhookHandler, handler))
                if kind == "gitea"
                else github_hook(secret, cast(WebhookHandler, handler))
            ),
            methods=["POST"],
        )
        for key, (kind, secret, handler) in (source_webhooks or {}).items()
    ]
    # A source may itself be called "github" or "gitea": its own route wins.
    taken = {f"/webhooks/{key}" for key in source_webhooks or {}}
    top_level = [
        route
        for route in (
            Route(
                "/webhooks/github", github_hook(webhook_secret, on_github_webhook), methods=["POST"]
            ),
            Route(
                "/webhooks/gitea",
                gitea_hook(gitea_webhook_secret, on_gitea_webhook),
                methods=["POST"],
            ),
        )
        if route.path not in taken
    ]

    return Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/approve", show, methods=["GET"]),
            Route("/approve", decide, methods=["POST"]),
            *top_level,
            *per_source,
        ]
    )

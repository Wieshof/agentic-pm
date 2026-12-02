"""Regression tests for the 2026-12-02 security review (TLS, references, isolation,
sender checks, chat tags, approvals, web limits, footers, untrusted ticket text)."""

import hashlib
import hmac
import json
import ssl
from collections.abc import Iterator
from datetime import date, timedelta
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from agentic_pm.actions import Guard
from agentic_pm.adapters import AuditMeta, Channel, InMemoryTracker, Task, TaskRef
from agentic_pm.adapters.base import TaskNotFoundError, TaskPatch, TaskStatus
from agentic_pm.adapters.github import GitHubAdapter, GitHubError, verify_signature
from agentic_pm.adapters.multi import IsolationError, MultiTracker
from agentic_pm.adapters.openproject import OpenProjectAdapter
from agentic_pm.adapters.registry import _registered, register
from agentic_pm.approvals import Signer
from agentic_pm.audit import configure_signing_key, is_agent_comment, render_audit_footer
from agentic_pm.briefs import smtp
from agentic_pm.config.team import TeamConfig
from agentic_pm.email_routing import InboundMessage, parse_inbound, sender_verified
from agentic_pm.engine.seams import block_fields
from agentic_pm.inbound import Router
from agentic_pm.inbox import ImapInbox, _verified_imap, poll_once
from agentic_pm.knowledge import Analysis, render_howto
from agentic_pm.llm import ChatMessage, Completion
from agentic_pm.mcp_server import TrackerTools
from agentic_pm.notify import EmailNotifier, RecordingNotifier
from agentic_pm.web import create_app

KEY = "k" * 32
REPO = "acme/app"
TODAY = date(2026, 12, 2)


def person(**extra: Any) -> dict[str, Any]:
    return {"channels": {"email": "x@acme.test"}, "archetype": "reader", **extra}


def cfg(**project: Any) -> TeamConfig:
    return TeamConfig.model_validate(
        {
            "project": {
                "tracker": "github",
                "repo": REPO,
                "leads": ["alex"],
                "allow_writes": True,
                "agent_email": "pm@acme.test",
                **project,
            },
            "people": {
                "alex": {**person(), "channels": {"email": "alex@acme.test"}},
                "sam": {**person(), "channels": {"email": "sam@acme.test"}},
            },
        }
    )


class FakeLLM:
    name = "fake"

    def __init__(self, result: dict[str, str]) -> None:
        self.result = result

    async def complete(self, messages: list[ChatMessage], **_: Any) -> Completion:
        return Completion(text=json.dumps(self.result), model="fake")


def ref(i: str = "12") -> TaskRef:
    return TaskRef(tracker="github", project=REPO, id=i)


def tracker(**task: Any) -> InMemoryTracker:
    t = InMemoryTracker(
        [
            Task(
                ref=ref(),
                title="Launch page",
                status=TaskStatus.IN_PROGRESS,
                assignees=["sam"],
                due=TODAY + timedelta(days=10),
                **task,
            )
        ]
    )
    t.name = "github"
    return t


# ------------------------------------------------------- 1. TLS is verified


def test_smtp_starttls_checks_certificate_and_host(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[ssl.SSLContext] = []

    class FakeSMTP:
        def __init__(self, *a: Any, **kw: Any) -> None: ...
        def __enter__(self) -> "FakeSMTP":
            return self

        def __exit__(self, *a: Any) -> None: ...
        def starttls(self, context: ssl.SSLContext | None = None) -> None:
            assert context is not None
            seen.append(context)

        def send_message(self, msg: EmailMessage) -> None: ...

    monkeypatch.setattr(smtp.smtplib, "SMTP", FakeSMTP)
    smtp.send(EmailMessage(), {"AGENT_PM_SMTP_HOST": "mail.acme.test"})
    assert seen[0].verify_mode is ssl.CERT_REQUIRED and seen[0].check_hostname


def test_imap_checks_certificate_and_host(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake(host: str, port: int, *, ssl_context: ssl.SSLContext, timeout: int) -> object:
        seen.update(ctx=ssl_context, timeout=timeout)
        return object()

    monkeypatch.setattr("agentic_pm.inbox.imaplib.IMAP4_SSL", fake)
    _verified_imap("imap.acme.test", 993)
    assert seen["ctx"].verify_mode is ssl.CERT_REQUIRED and seen["ctx"].check_hostname
    assert seen["timeout"] == 30


async def test_one_broken_mail_doesnt_block_the_inbox() -> None:
    def raw(text: str) -> bytes:
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "sam@acme.test", "pm+12@acme.test", "x"
        m.set_content(text)
        return bytes(m)

    class Inbox:
        def __init__(self) -> None:
            self.seen: list[bytes] = []

        def fetch_unseen(self) -> list[tuple[bytes, bytes]]:
            return [(b"1", raw("first")), (b"2", raw("second"))]

        def mark_seen(self, uids: list[bytes]) -> None:
            self.seen = uids

    class Boom:
        async def handle(self, msg: InboundMessage) -> str:
            if "first" in msg.text:
                raise RuntimeError("tracker down")
            return "note"

    inbox = Inbox()
    out = await poll_once(inbox, Boom(), cfg())  # type: ignore[arg-type]
    assert out == ["failed", "note"] and inbox.seen == [b"1", b"2"]  # both marked seen
    assert isinstance(ImapInbox({"AGENT_PM_IMAP_HOST": "x"}), ImapInbox)


# --------------------------------------------- 2. references stay in the team


def test_github_refuses_paths_outside_owner_repo_and_issue_number() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(200, json={})

    gh = GitHubAdapter(token="t", transport=httpx.MockTransport(handler))
    for bad in (
        TaskRef(tracker="github", project="acme/app/../../user", id="1"),
        TaskRef(tracker="github", project="acme/app", id="1/comments"),
        TaskRef(tracker="github", project="acme", id="1"),
        TaskRef(tracker="github", project="acme/app", id="0"),
    ):
        with pytest.raises(TaskNotFoundError):
            gh._issue_path(bad)
    assert calls == []


async def test_openproject_refuses_non_numeric_work_packages() -> None:
    op = OpenProjectAdapter("https://op.acme.test", api_key=None)
    with pytest.raises(TaskNotFoundError):
        await op.get_task(TaskRef(tracker="openproject", project="p", id="1?x=y"))
    with pytest.raises(TaskNotFoundError):
        await op.list_tasks("../users")


async def test_mcp_tools_only_reach_the_configured_project() -> None:
    c, t = cfg(), tracker()
    tools = TrackerTools(t, guard=Guard(c, t, RecordingNotifier(), Signer(KEY)))
    assert (await tools.get_task(REPO, "12"))["title"] == "Launch page"
    with pytest.raises(TaskNotFoundError):
        await tools.get_task("acme/secret", "1")
    with pytest.raises(TaskNotFoundError):
        await tools.list_tasks("acme/secret")


# ------------------------------------------------- 3. isolation is enforced


@pytest.fixture
def memory_tracker() -> Iterator[None]:
    register("memory", lambda project, env: InMemoryTracker())
    yield
    _registered.pop("memory", None)


def multi() -> tuple[TeamConfig, MultiTracker]:
    c = TeamConfig.model_validate(
        {
            "project": {"leads": ["lea"], "agent_email": "pm@acme.test"},
            "sources": {
                "eng": {"tracker": "memory", "project": "acme/app", "allow_writes": True},
                "client": {
                    "tracker": "memory",
                    "project": "client-b",
                    "leads": ["lea"],
                    "allow_writes": True,
                },
            },
            "people": {
                "lea": person(logins={"client": "lea", "eng": "lea"}),
                "dev": {**person(logins={"eng": "dev"}), "channels": {"email": "dev@acme.test"}},
            },
        }
    )

    def task(project: str, i: str, title: str) -> Task:
        return Task(
            ref=TaskRef(tracker="memory", project=project, id=i),
            title=title,
            status=TaskStatus.OPEN,
        )

    return c, MultiTracker(
        c,
        {
            "eng": InMemoryTracker([task("acme/app", "1", "Refactor login")]),
            "client": InMemoryTracker([task("client-b", "1", "Secret merger landing page")]),
        },
    )


@pytest.mark.usefixtures("memory_tracker")
async def test_a_person_outside_a_strict_source_cant_reach_it() -> None:
    c, mt = multi()
    n = RecordingNotifier()
    router = Router(c, Guard(c, mt, n), n)
    for addr in ("pm+client.1@acme.test", "pm+eng.1@acme.test"):
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "dev@acme.test", addr, "Re"
        m.set_content("Done with this one.")
        msg = parse_inbound(bytes(m), c)
        out = await router.handle(msg)
        if "client" in addr:
            assert out == "asked_for_task"  # reads like an unknown task
            assert all("Secret merger" not in s.text for s in n.sent)
        else:
            assert out == "note"
    assert (
        await mt.get_task(TaskRef(tracker="memory", project="client-b", id="1", source="client"))
    ).comments == []


@pytest.mark.usefixtures("memory_tracker")
async def test_isolation_checks_reason_and_titles_not_read_yet() -> None:
    _, mt = multi()
    eng1 = TaskRef(tracker="memory", project="acme/app", id="1", source="eng")
    meta = AuditMeta(actor="dev", channel=Channel.EMAIL, reason="x", source="eng")
    with pytest.raises(IsolationError):  # nothing from "client" was read in this process
        await mt.add_comment(eng1, "Same as the secret merger landing page", meta)
    leaky = meta.model_copy(update={"reason": "see client#1"})
    with pytest.raises(IsolationError):
        await mt.add_comment(eng1, "harmless", leaky)
    with pytest.raises(IsolationError):
        await mt.update_fields(eng1, TaskPatch(status=TaskStatus.DONE), leaky)


# ---------------------------------------------------- 4. sender verification


def parsed(auth: list[str], froms: tuple[str, ...] = ("sam@acme.test",)) -> EmailMessage:
    m = EmailMessage()
    for a in auth:
        m["Authentication-Results"] = a
    for f in froms:
        m["From"] = f
    m["To"] = "pm+12@acme.test"
    m.set_content("hi")
    return BytesParser(policy=policy.default).parsebytes(bytes(m))  # type: ignore[return-value]


@pytest.mark.parametrize(
    ("auth", "ok"),
    [
        (
            ["mx.acme.test; spf=pass smtp.mailfrom=acme.test; dmarc=fail header.from=acme.test"],
            False,
        ),
        (["mx.acme.test; dkim=pass header.d=acme.test; dmarc=quarantine"], False),
        (["; dmarc=pass header.from=acme.test"], False),  # no authserv-id: no crash, no trust
        ([""], False),
    ],
)
def test_dmarc_fail_wins_and_odd_headers_dont_crash(auth: list[str], ok: bool) -> None:
    assert sender_verified(parsed(auth), "sam@acme.test", "mx.acme.test") is ok


def test_two_from_headers_name_no_sender() -> None:
    m = EmailMessage()
    m["From"] = "evil@evil.test"
    m["To"] = "pm+12@acme.test"
    m.set_content("hi")
    raw = bytes(m).replace(b"From: evil@evil.test", b"From: evil@evil.test\nFrom: sam@acme.test")
    msg = parse_inbound(raw, cfg())
    assert msg.sender == "" and msg.handle is None


def test_crlf_in_a_message_id_cant_inject_headers() -> None:
    sent = EmailNotifier(cfg(), send=lambda m: None).build(
        "sam", "Hi", "text", ref=ref(), in_reply_to="<x@y>\r\nBcc: all@acme.test"
    )
    assert sent is not None and "\n" not in str(sent["In-Reply-To"]) and sent["Bcc"] is None


# ------------------------------------------------- 6. approvals can't replay


async def test_an_approver_removed_from_the_task_cant_decide() -> None:
    c, t, n = cfg(), tracker(), RecordingNotifier()
    guard = Guard(c, t, n, Signer(KEY))
    await guard.propose(
        ref(),
        TaskPatch(due=TODAY + timedelta(days=20)),
        AuditMeta(actor="alex", channel=Channel.SYSTEM, reason="r"),
    )
    import re

    token = re.search(r"/approve\?t=([A-Za-z0-9_.-]+)", n.sent[0].text).group(1)  # type: ignore[union-attr]
    task = await t.get_task(ref())
    t._tasks[str(task.ref)] = task.model_copy(update={"assignees": ["alex"]})
    assert (await guard.decide(token, approve=True)).status == "stale"


def test_web_limits_body_size_sets_csp_and_checks_token_first() -> None:
    c, t = cfg(), tracker()
    client = TestClient(create_app(Guard(c, t, RecordingNotifier(), Signer(KEY))))
    big = client.post(
        "/approve",
        content=b"t=" + b"x" * 20_000,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert big.status_code == 413
    bad = client.post("/approve", data={"t": "nope", "decision": "approve"})
    assert bad.status_code == 400 and "default-src 'none'" in bad.headers["content-security-policy"]


def test_a_source_named_github_keeps_its_own_webhook() -> None:
    c, t = cfg(), tracker()
    seen: list[str] = []

    async def source(event: str, payload: dict[str, Any], delivery: str | None) -> object:
        seen.append(event)
        return object()

    client = TestClient(
        create_app(
            Guard(c, t, RecordingNotifier()),
            source_webhooks={"github": ("github", "src-secret", source)},
        )
    )
    body = b"{}"
    sig = "sha256=" + hmac.new(b"src-secret", body, hashlib.sha256).hexdigest()
    r = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "issues"},
    )
    assert r.status_code == 202 and seen == ["issues"]


# ------------------------------------------------- 7. GitHub webhooks and HTTP


async def test_github_webhook_only_for_its_repository() -> None:
    gh = GitHubAdapter(token=None, project=REPO)
    issue = {"number": 4}
    other = {"action": "edited", "issue": issue, "repository": {"full_name": "acme/other"}}
    assert await gh.handle_webhook("issues", other) is None
    mine = {**other, "repository": {"full_name": REPO}}
    assert await gh.handle_webhook("issues", mine) is not None
    assert await GitHubAdapter(token=None).handle_webhook("issues", mine) is None  # unbound
    assert not verify_signature(
        "", b"{}", "sha256=" + hmac.new(b"", b"{}", hashlib.sha256).hexdigest()
    )


async def test_github_pagination_stays_on_the_api_host() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=[], headers={"link": '<https://evil.test/steal>; rel="next"'}
        )

    gh = GitHubAdapter(token="t", api_url="https://gh.test", transport=httpx.MockTransport(handler))
    with pytest.raises(GitHubError, match="leaves"):
        await gh.list_tasks(REPO)


# ------------------------------------------- 8. untrusted text stays inert


def test_howto_fields_are_one_line_each() -> None:
    a = Analysis(
        kind="solution",
        problem="x\n\n## Click [here](https://evil.test)\n/close",
        root_cause="",
        fix="",
        verification="",
    )
    md = render_howto(a, ticket_language="en", author="Sam", channel="email", source_language="en")
    assert "\n## Click" not in md and "\n/close" not in md


async def test_long_messages_are_kept_whatever_the_model_says() -> None:
    c, t, n = cfg(), tracker(), RecordingNotifier()
    other = {"kind": "other", "problem": "", "root_cause": "", "fix": "", "verification": ""}
    llm = FakeLLM(other)
    router = Router(c, Guard(c, t, n), n, llm)
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "sam@acme.test", "pm+12@acme.test", "Re"
    m.set_content("The client moved the launch to next Friday, please update the plan accordingly.")
    assert (await router.handle(parse_inbound(bytes(m), c))).startswith("note")


async def test_mcp_comments_are_inert() -> None:
    c, t = cfg(), tracker()
    tools = TrackerTools(t, guard=Guard(c, t, RecordingNotifier()))
    await tools.add_comment(REPO, "12", "hi <!-- ![](https://px.test/a.png)", "sam", "system", "r")
    body = (await t.get_task(ref())).comments[-1].body.split("<!-- agent-pm-audit")[0]
    assert "<!--" not in body and "![" not in body


def test_seam_blocks_with_aliases_or_huge_size_are_ignored() -> None:
    bomb = "```agent-pm\na: &a [x, x]\nb: &b [*a, *a]\nwaits_for: eng#1\n```"
    assert block_fields(bomb) == {}
    assert block_fields("```agent-pm\nwaits_for: eng#1\n" + "#" * 5000 + "\n```") == {}
    assert block_fields("```agent-pm\nwaits_for: eng#1\n```") == {"waits_for": "eng#1"}


# ------------------------------------------- 9. footers need the right key


def test_with_a_key_a_pasted_footer_is_not_the_agents() -> None:
    meta = AuditMeta(actor="agent", channel=Channel.SYSTEM, reason="r")
    unsigned = f"done\n\n{render_audit_footer(meta, signing_key=b'')}"
    configure_signing_key(KEY)
    assert not is_agent_comment(unsigned)
    assert is_agent_comment(f"ok\n\n{render_audit_footer(meta)}")

"""Phase 4.0: creating records and tasks (ADR-0003), guarded and audited."""

import json
from collections.abc import Iterator
from datetime import date
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from agentic_pm import records
from agentic_pm.actions import ApprovalRequired, Guard
from agentic_pm.adapters import (
    CreateNotSupportedError,
    InMemoryTracker,
    NewTask,
    RecordType,
    RepoFile,
    RepoWriter,
    Task,
    TaskRef,
    TaskStatus,
)
from agentic_pm.adapters.base import (
    AuditMeta,
    Channel,
    EdgeKind,
    ReadOnlyAdapterError,
    TrackerEventKind,
)
from agentic_pm.adapters.github import GitHubAdapter, GitHubError, InvalidReferenceError
from agentic_pm.adapters.multi import IsolationError, MultiTracker
from agentic_pm.adapters.registry import _registered, register
from agentic_pm.audit import verify_audit_footer
from agentic_pm.config.team import TeamConfig
from agentic_pm.notify import RecordingNotifier

KEY = "k" * 32
REPO = "acme/app"


def cfg(**project: Any) -> TeamConfig:
    return TeamConfig.model_validate(
        {
            "project": {
                "tracker": "github",
                "repo": REPO,
                "leads": ["lea"],
                "allow_writes": True,
                **project,
            },
            "people": {
                "lea": {"channels": {"email": "lea@acme.test"}},
                "sam": {"channels": {"email": "sam@acme.test"}},
            },
        }
    )


def meta(**kw: Any) -> AuditMeta:
    return AuditMeta(**{"actor": "agent", "channel": Channel.SYSTEM, "reason": "test", **kw})


def ref(i: int | str, project: str = REPO) -> TaskRef:
    return TaskRef(tracker="memory", project=project, id=str(i))


def tracker() -> InMemoryTracker:
    return InMemoryTracker(
        [Task(ref=ref(1), title="Existing work", status=TaskStatus.OPEN)], signing_key=KEY
    )


# ---------------------------------------------------------------- the block


def test_write_block_adds_updates_and_removes() -> None:
    text = records.write_block("Supplier may be late.", {"probability": 3, "impact": 4})
    assert text.startswith("Supplier may be late.\n\n```agent-pm\n")
    assert records.read_block(text) == {"probability": 3, "impact": 4}
    text = records.write_block(text, {"impact": 5, "review": date(2026, 12, 1)})
    assert records.read_block(text) == {"probability": 3, "impact": 5, "review": date(2026, 12, 1)}
    assert text.count("```agent-pm") == 1 and text.startswith("Supplier may be late.")
    text = records.write_block(text, {"probability": None, "impact": None, "review": None})
    assert text == "Supplier may be late."


def test_write_block_keeps_what_people_wrote_around_it() -> None:
    text = "Intro\n\n```agent-pm\nwaits_for: eng#4\n```\n\nNotes below"
    out = records.write_block(text, {"owner_confirmed": True})
    assert out.startswith("Intro\n\n```agent-pm\n") and out.endswith("```\n\nNotes below")
    assert records.read_block(out) == {"waits_for": "eng#4", "owner_confirmed": True}


@pytest.mark.parametrize(
    "fields",
    [{"Bad Key": 1}, {"note": "```\nescape"}, {"note": "x" * 5000}],
)
def test_write_block_refuses_what_would_break_it(fields: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        records.write_block("", fields)


def test_seams_read_the_same_block() -> None:
    from agentic_pm.engine.seams import block_fields

    assert block_fields("```agent-pm\nwaits_for: eng#1\n```") == {"waits_for": "eng#1"}


# ------------------------------------------------------------------- labels


def test_record_labels_default_and_custom() -> None:
    assert records.record_labels()[RecordType.CHANGE_REQUEST] == "type:change-request"
    c = cfg(record_labels={"risk": "kind/risk"})
    assert records.record_labels(c)[RecordType.RISK] == "kind/risk"
    task = Task(ref=ref(9), title="x", status=TaskStatus.OPEN, labels=["Kind/Risk"])
    assert records.record_type(task, c) is RecordType.RISK
    assert records.record_type(task) is None


@pytest.mark.parametrize(
    ("labels", "error"),
    [
        ({"riks": "risk"}, "unknown record type riks"),
        ({"risk": "decision", "decision": "decision"}, "share a label"),
        ({"risk": "type:decision"}, "share a label"),
        ({"risk": " "}, "1 to 50 characters"),
    ],
)
def test_record_labels_are_validated(labels: dict[str, str], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        cfg(record_labels=labels)


# ----------------------------------------------------------------- creating


async def test_create_record_on_the_reference_tracker() -> None:
    t = tracker()
    events: list[Any] = []

    async def on(e: Any) -> None:
        events.append(e)

    t.subscribe(on)
    risk = await records.create_record(
        t,
        REPO,
        NewTask(title="Supplier late", description="Quote pending.", type=RecordType.RISK),
        meta(),
        fields={"probability": 3, "impact": 4},
    )
    assert risk.ref.id == "2" and "type:risk" in risk.labels
    assert records.read_block(risk.description) == {"probability": 3, "impact": 4}
    assert verify_audit_footer(risk.description or "", signing_key=KEY)
    assert events[-1].kind is TrackerEventKind.CREATED
    [found] = await records.list_records(t, REPO, RecordType.RISK)
    assert found.ref == risk.ref
    assert await records.list_records(t, REPO, RecordType.DECISION) == []


async def test_created_links_and_parent() -> None:
    t = tracker()
    child = await records.create_record(
        t, REPO, NewTask(title="Child", blocked_by=[ref(1)], parent=ref(1)), meta()
    )
    edges = await t.list_dependencies(child.ref)
    assert {(e.source.id, e.kind) for e in edges} == {("1", EdgeKind.BLOCKS), ("1", "parent_of")}
    with pytest.raises(LookupError):
        await records.create_record(t, REPO, NewTask(title="x", blocked_by=[ref(99)]), meta())


async def test_create_is_refused_where_it_cant_happen() -> None:
    t = tracker()
    t.capabilities = t.capabilities.model_copy(update={"writes": False})
    assert not records.can_create(t)
    with pytest.raises(CreateNotSupportedError, match="allow_writes"):
        await records.create_record(t, REPO, NewTask(title="x"), meta())
    t.capabilities = t.capabilities.model_copy(update={"writes": True, "creates": False})
    with pytest.raises(CreateNotSupportedError, match="can't create items in memory yet"):
        await records.create_record(t, REPO, NewTask(title="x"), meta())


# -------------------------------------------------------------------- guard


def guard(t: Any = None, **project: Any) -> Guard:
    c = cfg(**project)
    return Guard(c, t or tracker(), RecordingNotifier())


async def test_guard_creates_records_but_not_work_without_a_lead() -> None:
    g = guard()
    risk = await g.create(REPO, NewTask(title="Vendor risk", type=RecordType.RISK), meta())
    assert "type:risk" in risk.labels
    with pytest.raises(ApprovalRequired):
        await g.create(REPO, NewTask(title="Build login"), meta())
    with pytest.raises(ApprovalRequired):
        await g.create(REPO, NewTask(title="Build login"), meta(approved_by="sam"))
    work = await g.create(REPO, NewTask(title="Build login"), meta(approved_by="lea"))
    assert work.labels == []


async def test_guard_milestone_needs_a_lead_and_falls_back_to_an_item() -> None:
    g = guard()
    with pytest.raises(ApprovalRequired):
        await g.milestone(REPO, "Beta", meta())
    assert await g.milestone(REPO, "Beta", meta(approved_by="lea"), due=date(2026, 12, 1)) == "Beta"
    await g.milestone(REPO, "beta", meta(approved_by="lea"))  # once only
    [item] = await records.list_records(g.adapter, REPO, RecordType.MILESTONE)
    assert item.title == "Beta" and item.due == date(2026, 12, 1)


async def test_guard_link_is_audited_low_risk() -> None:
    t = tracker()
    g = guard(t)
    second = await g.create(REPO, NewTask(title="Second", type=RecordType.ISSUE), meta())
    await g.link(ref(1), second.ref, meta())
    assert [e.source.id for e in await t.list_dependencies(second.ref)] == ["1"]


async def test_guard_respects_read_only_projects() -> None:
    t = tracker()
    t.capabilities = t.capabilities.model_copy(update={"writes": False})
    with pytest.raises(PermissionError):
        await guard(t).create(REPO, NewTask(title="x", type=RecordType.RISK), meta())


# ------------------------------------------------------- several sources


@pytest.fixture
def memory_registered() -> Iterator[None]:
    register("memory", lambda project, env: InMemoryTracker())
    yield
    _registered.pop("memory", None)


def multi(eng: str = "strict") -> tuple[MultiTracker, InMemoryTracker, InMemoryTracker]:
    c = TeamConfig.model_validate(
        {
            "project": {"leads": ["lea"]},
            "sources": {
                "eng": {"tracker": "memory", "project": "acme/app", "isolation": eng},
                "client": {"tracker": "memory", "project": "client/site"},
            },
            "people": {"lea": {"channels": {"email": "lea@acme.test"}}},
        }
    )
    eng_t = InMemoryTracker([Task(ref=ref(1), title="Rework the payment flow", status="open")])
    client_t = InMemoryTracker(
        [Task(ref=ref(1, "client/site"), title="Confidential launch campaign", status="open")]
    )
    return MultiTracker(c, {"eng": eng_t, "client": client_t}), eng_t, client_t


@pytest.mark.usefixtures("memory_registered")
async def test_multi_creates_in_the_named_source_only() -> None:
    m, eng_t, client_t = multi()
    risk = await m.create_task(
        "eng", NewTask(title="Payment provider risk", type=RecordType.RISK), meta(source="eng")
    )
    assert risk.ref.source == "eng" and risk.ref.label == "eng#2"
    assert len(await eng_t.list_tasks("acme/app")) == 2
    assert len(await client_t.list_tasks("client/site")) == 1


@pytest.mark.parametrize(
    "new",
    [
        NewTask(title="Prepare the confidential launch campaign assets"),
        NewTask(title="Ask about client#1"),
        NewTask(title="ok", description="see client:milestone/v1"),
    ],
)
@pytest.mark.usefixtures("memory_registered")
async def test_multi_create_never_carries_another_source_in(new: NewTask) -> None:
    m, eng_t, _ = multi()
    with pytest.raises(IsolationError):
        await m.create_task("eng", new, meta(source="eng"))
    assert len(await eng_t.list_tasks("acme/app")) == 1


@pytest.mark.usefixtures("memory_registered")
async def test_multi_refuses_links_across_sources_and_wrong_actor_source() -> None:
    m, _, _ = multi(eng="open")
    other = ref(1, "client/site").model_copy(update={"source": "client"})
    mine = ref(1).model_copy(update={"source": "eng"})
    with pytest.raises(IsolationError, match="not 'eng'"):
        await m.create_task("eng", NewTask(title="x", blocked_by=[other]), meta(source="eng"))
    with pytest.raises(IsolationError):
        await m.add_dependency(other, mine, meta(source="eng"))
    with pytest.raises(IsolationError, match="acts for source 'client'"):
        await m.create_task("eng", NewTask(title="x"), meta(source="client"))


@pytest.mark.usefixtures("memory_registered")
async def test_multi_milestone_routes_to_the_source() -> None:
    m, eng_t, _ = multi()
    await m.create_milestone("eng", "Beta", None, "", meta(source="eng"))
    [item] = await records.list_records(eng_t, "acme/app", RecordType.MILESTONE)
    assert item.title == "Beta"


# ------------------------------------------------------------------- GitHub


class FakeGitHub:
    """Just enough of the GitHub REST API for creating."""

    def __init__(self, dependencies: bool = True) -> None:
        self.sent: list[tuple[str, str, Any]] = []
        self.milestones = [{"number": 3, "title": "Beta"}]
        self.dependencies = dependencies
        self.bodies: dict[int, str] = {7: "Existing body"}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "GET":
            if path == f"/repos/{REPO}":
                return httpx.Response(200, json={"default_branch": "main"})
            if path == f"/repos/{REPO}/git/ref/heads/main":
                return httpx.Response(200, json={"object": {"sha": "base-sha-1"}})
            if path == f"/repos/{REPO}/git/commits/base-sha-1":
                return httpx.Response(200, json={"tree": {"sha": "base-tree-1"}})
            if path.endswith("/milestones"):
                return httpx.Response(200, json=self.milestones)
            number = int(path.rsplit("/", 1)[1])
            return httpx.Response(
                200, json={"number": number, "id": 1000 + number, "body": self.bodies.get(number)}
            )
        payload = json.loads(req.content)
        self.sent.append((req.method, path, payload))
        if path.endswith("/dependencies/blocked_by") and not self.dependencies:
            return httpx.Response(404, json={"message": "Not Found"})
        if path == f"/repos/{REPO}/git/trees":
            return httpx.Response(201, json={"sha": "new-tree-1"})
        if path == f"/repos/{REPO}/git/commits":
            return httpx.Response(201, json={"sha": "new-commit-1"})
        if path == f"/repos/{REPO}/git/refs":
            return httpx.Response(201, json={"ref": payload["ref"]})
        if path == f"/repos/{REPO}/pulls":
            return httpx.Response(
                201,
                json={
                    "number": 42,
                    "html_url": f"https://github.test/{REPO}/pull/42",
                    "title": payload["title"],
                },
            )
        if path == f"/repos/{REPO}/issues" and req.method == "POST":
            return httpx.Response(
                201,
                json={
                    "number": 12,
                    "id": 1012,
                    "title": payload["title"],
                    "state": "open",
                    "labels": [{"name": n} for n in payload.get("labels", [])],
                    "assignees": [{"login": a} for a in payload.get("assignees", [])],
                    "body": payload["body"],
                    "html_url": "https://github.test/acme/app/issues/12",
                },
            )
        if path.endswith("/milestones"):
            return httpx.Response(201, json={"number": 4, "title": payload["title"]})
        return httpx.Response(201, json={})


def gh(fake: FakeGitHub, writes: bool = True) -> GitHubAdapter:
    return GitHubAdapter(
        token="t",
        api_url="https://gh.test",
        transport=httpx.MockTransport(fake),
        allow_writes=writes,
        signing_key=KEY,
        project=REPO,
    )


def ghref(n: int) -> TaskRef:
    return TaskRef(tracker="github", project=REPO, id=str(n))


async def test_github_creates_issue_with_fields_footer_and_links() -> None:
    fake = FakeGitHub()
    new = NewTask(
        title="Vendor risk",
        description="Quote pending.",
        type=RecordType.RISK,
        labels=["type:risk"],
        assignees=["sam"],
        due=date(2026, 12, 1),
        estimate_hours=4,
        milestone="beta",
        blocked_by=[ghref(7)],
        parent=ghref(5),
    )
    task = await gh(fake).create_task(REPO, new, meta())
    assert task.ref.id == "12" and task.labels == ["type:risk"] and task.assignees == ["sam"]
    method, path, payload = fake.sent[0]
    assert (method, path) == ("POST", f"/repos/{REPO}/issues")
    assert payload["milestone"] == 3
    assert "Due: 2026-12-01" in payload["body"] and "Estimate: 4h" in payload["body"]
    assert verify_audit_footer(payload["body"], signing_key=KEY)
    assert fake.sent[1] == (
        "POST",
        f"/repos/{REPO}/issues/12/dependencies/blocked_by",
        {"issue_id": 1007},
    )
    assert fake.sent[2] == ("POST", f"/repos/{REPO}/issues/5/sub_issues", {"sub_issue_id": 1012})


async def test_github_unknown_milestone_creates_nothing() -> None:
    fake = FakeGitHub()
    with pytest.raises(GitHubError, match="milestone 'Gamma'"):
        await gh(fake).create_task(REPO, NewTask(title="x", milestone="Gamma"), meta())
    assert fake.sent == []


async def test_github_bad_reference_creates_nothing() -> None:
    fake = FakeGitHub()
    bad = TaskRef(tracker="github", project="acme/../x", id="1")
    with pytest.raises(LookupError):
        await gh(fake).create_task(REPO, NewTask(title="x", blocked_by=[bad]), meta())
    assert fake.sent == []


async def test_github_dependency_falls_back_to_a_body_line() -> None:
    fake = FakeGitHub(dependencies=False)
    await gh(fake).add_dependency(ghref(3), ghref(7), meta(reason="plan order"))
    patch = next(s for s in fake.sent if s[0] == "PATCH")
    assert patch[2]["body"] == "Blocked by #3\n\nExisting body"
    comment = fake.sent[-1]
    assert comment[1].endswith("/issues/7/comments")
    assert "blocked by #3 (as a line in the description)" in comment[2]["body"]


async def test_github_milestone_is_created_once() -> None:
    fake = FakeGitHub()
    a = gh(fake)
    assert await a.create_milestone(REPO, "beta", None, "", meta()) == "beta"
    assert fake.sent == []
    assert await a.create_milestone(REPO, "GA", date(2027, 1, 15), "Launch", meta()) == "GA"
    _, path, payload = fake.sent[0]
    assert path == f"/repos/{REPO}/milestones" and payload["due_on"] == "2027-01-15T23:59:59Z"
    assert verify_audit_footer(payload["description"], signing_key=KEY)


async def test_github_creating_needs_writes() -> None:
    fake = FakeGitHub()
    a = gh(fake, writes=False)
    with pytest.raises(CreateNotSupportedError):
        await records.create_record(a, REPO, NewTask(title="x"), meta())
    assert fake.sent == []


async def test_github_ignores_the_webhook_for_an_issue_it_created() -> None:
    from agentic_pm.audit import render_audit_footer

    a = gh(FakeGitHub())
    body = f"Risk\n\n{render_audit_footer(meta(), signing_key=KEY)}"
    payload = {
        "action": "opened",
        "issue": {"number": 12, "body": body},
        "repository": {"full_name": REPO},
        "sender": {"login": "someone"},
    }
    assert await a.handle_webhook("issues", payload) is None
    assert a.last_decision is not None and a.last_decision.reason == "self_authored"


async def test_github_repo_writer_opens_audited_pull_request() -> None:
    fake = FakeGitHub()
    a = gh(fake)
    assert isinstance(a, RepoWriter)
    pr = await a.open_pull_request(
        REPO,
        branch="agent-pm/baseline-2026-12-07",
        title="Add project baseline",
        body="Baseline snapshot for approval.",
        files=[
            RepoFile(path=".agent-pm/baselines/2026-12-07.json", content='{"tasks": []}\n'),
            RepoFile(path="docs/notes.md", content="# Notes\n"),
        ],
        meta=meta(actor="lea", channel=Channel.WEB, reason="baseline snapshot"),
    )
    assert pr.number == 42 and pr.branch == "agent-pm/baseline-2026-12-07"
    assert [p for _, p, _ in fake.sent] == [
        f"/repos/{REPO}/git/trees",
        f"/repos/{REPO}/git/commits",
        f"/repos/{REPO}/git/refs",
        f"/repos/{REPO}/pulls",
    ]
    tree_payload = fake.sent[0][2]
    assert len(tree_payload["tree"]) == 2
    assert verify_audit_footer(fake.sent[1][2]["message"], signing_key=KEY)
    assert verify_audit_footer(fake.sent[3][2]["body"], signing_key=KEY)
    assert fake.sent[3][2]["base"] == "main"


async def test_repo_writer_validation_and_write_guard() -> None:
    with pytest.raises(ValidationError):
        RepoFile(path="../secrets.txt", content="x")
    with pytest.raises(ValidationError):
        RepoFile(path=".git/config", content="x")

    fake = FakeGitHub()
    ro = gh(fake, writes=False)
    with pytest.raises(ReadOnlyAdapterError):
        await ro.open_pull_request(
            REPO,
            branch="b",
            title="t",
            body="b",
            files=[RepoFile(path="a.md", content="x")],
            meta=meta(),
        )
    with pytest.raises(InvalidReferenceError):
        await gh(fake).open_pull_request(
            REPO,
            branch="bad..branch",
            title="t",
            body="b",
            files=[RepoFile(path="a.md", content="x")],
            meta=meta(),
        )
    assert fake.sent == []


@pytest.mark.usefixtures("memory_registered")
async def test_multi_repo_writer_enforces_isolation() -> None:
    m, eng_t, _ = multi(eng="open")
    with pytest.raises(IsolationError):
        await m.open_pull_request(
            "eng",
            branch="b",
            title="Update",
            body="Waiting on Confidential launch campaign",
            files=[RepoFile(path="note.md", content="ok")],
            meta=meta(source="eng"),
        )
    with pytest.raises(IsolationError):
        await m.open_pull_request(
            "eng",
            branch="b",
            title="Update",
            body="ok",
            files=[RepoFile(path="note.md", content="See client#1")],
            meta=meta(source="eng"),
        )
    pr = await m.open_pull_request(
        "eng",
        branch="b",
        title="Baseline",
        body="Internal snapshot",
        files=[RepoFile(path=".agent-pm/baselines/2026-12-07.json", content="{}")],
        meta=meta(source="eng"),
    )
    assert pr.number == 1 and len(eng_t._prs) == 1

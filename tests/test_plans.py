"""Plan drafts: one tracker item, one approval link, created only as approved."""

import re
from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from agentic_pm import records
from agentic_pm.actions import Guard
from agentic_pm.adapters import InMemoryTracker, NewTask, RecordType, Task, TaskStatus
from agentic_pm.adapters.base import AuditMeta, Channel
from agentic_pm.approvals import ApprovalRequest, InvalidToken, PlanApproval, Signer
from agentic_pm.config.team import TeamConfig
from agentic_pm.notify import RecordingNotifier
from agentic_pm.plans import Plan, draft_problem, read_draft, render_draft
from agentic_pm.web import create_app

KEY = "p" * 32
REPO = "acme/app"


def plan(**over: Any) -> Plan:
    data: dict[str, Any] = {
        "goal": "Launch the customer portal",
        "milestones": [{"key": "m1", "title": "Beta", "due": "2027-01-15"}],
        "items": [
            {
                "key": "i1",
                "title": "Login with SSO",
                "milestone": "m1",
                "owner": "sam",
                "estimate_hours": 16,
                "acceptance": ["Users sign in with the company account"],
            },
            {"key": "i2", "title": "Invoice list", "milestone": "m1", "blocked_by": ["i1"]},
            {"key": "i3", "title": "Write the launch post", "blocked_by": ["i2"]},
        ],
        "questions": ["Which SSO provider?"],
    }
    data.update(over)
    return Plan.model_validate(data)


def cfg() -> TeamConfig:
    return TeamConfig.model_validate(
        {
            "project": {
                "tracker": "github",
                "repo": REPO,
                "leads": ["lea"],
                "allow_writes": True,
                "control_plane_url": "https://pm.example.com",
                "ticket_language": "en",
            },
            "people": {
                "lea": {"channels": {"email": "lea@acme.test"}, "language": "de"},
                "sam": {"channels": {"email": "sam@acme.test"}, "tracker_login": "sam-gh"},
            },
        }
    )


def meta() -> AuditMeta:
    return AuditMeta(actor="sam", channel=Channel.EMAIL, reason="Sponsor goal from Sam")


def setup(
    tracker: InMemoryTracker | None = None,
) -> tuple[Guard, InMemoryTracker, RecordingNotifier]:
    t = tracker or InMemoryTracker(signing_key=KEY)
    n = RecordingNotifier()
    return Guard(cfg(), t, n, Signer(KEY)), t, n


def token_from(text: str) -> str:
    m = re.search(r"/approve\?t=([A-Za-z0-9_.-]+)", text)
    assert m
    return m.group(1)


# -------------------------------------------------------------------- model


def test_plan_orders_items_after_their_blockers() -> None:
    p = plan(
        items=[
            {"key": "b", "title": "B", "blocked_by": ["a"]},
            {"key": "a", "title": "A"},
        ]
    )
    assert [i.key for i in p.order()] == ["a", "b"]


@pytest.mark.parametrize(
    ("items", "error"),
    [
        ([{"key": "a", "title": "A"}, {"key": "a", "title": "B"}], "keys used twice"),
        ([{"key": "a", "title": "A", "milestone": "m9"}], "unknown milestone"),
        ([{"key": "a", "title": "A", "blocked_by": ["zz"]}], "unknown blocked_by"),
        (
            [
                {"key": "a", "title": "A", "blocked_by": ["b"]},
                {"key": "b", "title": "B", "blocked_by": ["a"]},
            ],
            "dependency cycle",
        ),
        ([{"key": "Bad Key", "title": "A"}], "pattern"),
    ],
)
def test_plan_refuses_what_cant_be_created(items: list[dict[str, Any]], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        plan(items=items)


def test_digest_follows_the_content_only() -> None:
    assert plan().digest() == plan().digest()
    assert plan().digest() != plan(goal="Something else").digest()


def test_draft_roundtrip_and_readable_part() -> None:
    p = plan(goal="Launch <img src=x> portal")
    text = render_draft(p, "en")
    assert text.startswith("### Plan draft")
    assert "#### Beta (2027-01-15)" in text and "- **Invoice list** (after Login with SSO)" in text
    assert "&lt;img" in text.split("```agent-pm-plan")[0]  # readable part is inert
    assert read_draft(text) == p
    assert read_draft(render_draft(p, "de")) == p and "Planentwurf" in render_draft(p, "de")


def test_broken_drafts_are_not_read() -> None:
    assert read_draft("no block") is None
    assert draft_problem("no block") == "no agent-pm-plan block"
    broken = "```agent-pm-plan\ngoal: x\nitems: []\n```"
    assert read_draft(broken) is None
    assert (
        draft_problem(broken) == "items: List should have at least 1 item after validation, not 0"
    )
    bomb = "```agent-pm-plan\na: &a [x, x]\nb: [*a, *a]\n```"
    assert read_draft(bomb) is None and "aliases" in (draft_problem(bomb) or "")
    with pytest.raises(ValueError, match="```"):
        render_draft(plan(goal="sneaky ``` fence"), "en")


# ------------------------------------------------------------------- tokens


def test_tokens_say_what_they_approve() -> None:
    s = Signer(KEY)
    draft_ref = records.TaskRef(tracker="memory", project=REPO, id="1")
    token = s.sign(
        PlanApproval(
            ref=draft_ref,
            digest="d",
            reason="r",
            actor="sam",
            channel=Channel.EMAIL,
            approver="lea",
            exp=s.now() + 60,
        )
    )
    assert s.verify_plan(token).digest == "d"
    with pytest.raises(InvalidToken, match="plan draft"):
        s.verify(token)
    change = s.sign(
        ApprovalRequest(
            ref=draft_ref,
            patch=_patch(),
            before={},
            tier="high",
            reason="r",
            actor="sam",
            channel=Channel.EMAIL,
            approver="lea",
            exp=s.now() + 60,
        )
    )
    with pytest.raises(InvalidToken, match="not a plan draft"):
        s.verify_plan(change)


def _patch() -> Any:
    from agentic_pm.adapters.base import TaskPatch

    return TaskPatch(status=TaskStatus.DONE)


# ------------------------------------------------------------------ the flow


async def test_propose_writes_one_draft_and_asks_the_leads() -> None:
    g, t, n = setup()
    out = await g.propose_plan(REPO, plan(), meta())
    assert out.status == "pending" and out.waiting_for == ["lea"]
    [draft] = await t.list_tasks(REPO)
    assert draft.labels == ["type:plan-draft"] and draft.title.startswith("Plan draft: Launch")
    assert read_draft(draft.description) == plan()
    [msg] = n.sent
    assert msg.handle == "lea" and msg.subject.startswith("🙋 Dein OK gebraucht: Planentwurf #1")
    assert "1 Meilensteine und 3 Arbeitspakete" in msg.text
    assert "Waiting for Lea to approve" in draft.comments[-1].body


async def test_approve_creates_everything_in_order_then_closes_the_draft() -> None:
    g, t, n = setup()
    await g.propose_plan(REPO, plan(), meta())
    token = token_from(n.sent[0].text)
    out = await g.decide_plan(token, approve=True)
    assert out.status == "applied" and [r.id for r in out.created] == ["3", "4", "5"]
    m, s, inv, p = [await t.get_task(t_ref(i)) for i in (2, 3, 4, 5)]
    assert m.title == "Beta" and "type:milestone" in m.labels
    assert s.assignees == ["sam-gh"] and s.estimate_hours == 16 and s.milestone == "Beta"
    assert "- [ ] Users sign in with the company account" in (s.description or "")
    assert [e.source.id for e in await t.list_dependencies(inv.ref) if e.target == inv.ref] == ["3"]
    assert [e.source.id for e in await t.list_dependencies(p.ref) if e.target == p.ref] == ["4"]
    draft = await t.get_task(t_ref(1))
    assert draft.status is TaskStatus.DONE
    assert any(
        "Created:" in c.body and "#5 Write the launch post" in c.body for c in draft.comments
    )
    again = await g.decide_plan(token, approve=True)
    assert (
        again.status == "already_applied"
        and len(await t.list_tasks(REPO, include_closed=True)) == 5
    )


def t_ref(i: int) -> records.TaskRef:
    return records.TaskRef(tracker="memory", project=REPO, id=str(i))


async def test_decline_creates_nothing_and_ends_the_request() -> None:
    g, t, n = setup()
    await g.propose_plan(REPO, plan(), meta())
    token = token_from(n.sent[0].text)
    assert (await g.decide_plan(token, approve=False)).status == "declined"
    assert (await g.decide_plan(token, approve=True)).status == "already_declined"
    assert len(await t.list_tasks(REPO, include_closed=True)) == 1


async def test_an_edited_draft_gets_a_fresh_request_instead_of_stale_content() -> None:
    g, t, n = setup()
    await g.propose_plan(REPO, plan(), meta())
    old = token_from(n.sent[0].text)
    edited = plan(items=[{"key": "i1", "title": "Only this one"}], milestones=[])
    draft = await t.get_task(t_ref(1))
    t._tasks[str(draft.ref)] = draft.model_copy(update={"description": render_draft(edited, "en")})
    out = await g.decide_plan(old, approve=True)
    assert out.status == "changed" and len(await t.list_tasks(REPO)) == 1
    fresh = token_from(n.sent[-1].text)
    assert fresh != old and len(n.sent) == 2
    applied = await g.decide_plan(fresh, approve=True)
    assert applied.status == "applied"
    assert [(await t.get_task(r)).title for r in applied.created] == ["Only this one"]


async def test_unreadable_draft_leaves_a_note() -> None:
    g, t, n = setup()
    await g.propose_plan(REPO, plan(), meta())
    draft = await t.get_task(t_ref(1))
    t._tasks[str(draft.ref)] = draft.model_copy(update={"description": "people deleted it"})
    out = await g.decide_plan(token_from(n.sent[0].text), approve=True)
    assert out.status == "unreadable" and out.message == "no agent-pm-plan block"
    assert "couldn't read the plan" in (await t.get_task(t_ref(1))).comments[-1].body


async def test_someone_no_longer_a_lead_cant_approve() -> None:
    g, t, n = setup()
    await g.propose_plan(REPO, plan(), meta())
    token = token_from(n.sent[0].text)
    g.cfg = g.cfg.model_copy(
        update={"project": g.cfg.project.model_copy(update={"leads": ["sam"]})}
    )
    assert (await g.decide_plan(token, approve=True)).status == "stale"
    assert len(await t.list_tasks(REPO)) == 1


class FlakyTracker(InMemoryTracker):
    """Fails once on the n-th create, like a tracker timing out halfway."""

    def __init__(self, fail_at: int) -> None:
        super().__init__(signing_key=KEY)
        self.creates = 0
        self.fail_at = fail_at

    async def create_task(self, project: str, new: NewTask, meta: AuditMeta) -> Task:
        self.creates += 1
        if self.creates == self.fail_at:
            raise RuntimeError("tracker timed out")
        return await super().create_task(project, new, meta)


async def test_an_interrupted_plan_is_picked_up_without_duplicates() -> None:
    t = FlakyTracker(fail_at=4)  # draft, milestone, first item, then the second fails
    g, _, n = setup(t)
    await g.propose_plan(REPO, plan(), meta())
    token = token_from(n.sent[0].text)
    with pytest.raises(RuntimeError):
        await g.decide_plan(token, approve=True)
    out = await g.decide_plan(token, approve=True)
    assert out.status == "applied"
    titles = [x.title for x in await t.list_tasks(REPO, include_closed=True)]
    assert titles.count("Login with SSO") == 1 and titles.count("Beta") == 1
    assert sorted(titles[1:]) == ["Beta", "Invoice list", "Login with SSO", "Write the launch post"]


async def test_proposing_needs_writes_and_a_signing_key() -> None:
    t = InMemoryTracker(signing_key=KEY)
    g = Guard(cfg(), t, RecordingNotifier())
    with pytest.raises(RuntimeError, match="SIGNING_KEY"):
        await g.propose_plan(REPO, plan(), meta())
    t.capabilities = t.capabilities.model_copy(update={"writes": False})
    g2, _, _ = setup(t)
    with pytest.raises(PermissionError):
        await g2.propose_plan(REPO, plan(), meta())


async def test_plan_records_can_be_listed() -> None:
    g, t, _ = setup()
    await g.propose_plan(REPO, plan(), meta())
    [draft] = await records.list_records(t, REPO, RecordType.PLAN_DRAFT)
    assert draft.ref.id == "1"


# ---------------------------------------------------------------------- web


def test_approval_page_shows_the_plan_from_its_yaml_and_applies_it() -> None:
    import asyncio

    g, t, n = setup()
    asyncio.run(g.propose_plan(REPO, plan(), meta()))
    token = token_from(n.sent[0].text)
    client = TestClient(create_app(g))
    page = client.get(f"/approve?t={token}")
    assert page.status_code == 200
    assert "Login with SSO · Sam · 2d" in page.text and "Beta (2027-01-15)" in page.text
    assert "Which SSO provider?" in page.text and "Freigeben" in page.text
    assert len(asyncio.run(t.list_tasks(REPO))) == 1  # looking never creates
    done = client.post("/approve", data={"t": token, "decision": "approve"})
    assert done.status_code == 200 and "Erledigt, danke Lea" in done.text
    assert len(asyncio.run(t.list_tasks(REPO, include_closed=True))) == 5


def test_approval_page_warns_when_the_draft_changed() -> None:
    import asyncio

    g, t, n = setup()
    asyncio.run(g.propose_plan(REPO, plan(), meta()))
    draft = asyncio.run(t.get_task(t_ref(1)))
    edited = render_draft(plan(goal="Changed goal"), "en")
    t._tasks[str(draft.ref)] = draft.model_copy(update={"description": edited})
    page = TestClient(create_app(g)).get(f"/approve?t={token_from(n.sent[0].text)}")
    assert "Changed goal" in page.text and "Achtung: Der Entwurf hat sich geändert" in page.text


def test_new_task_for_plan_is_a_record() -> None:
    assert NewTask(title="x", type=RecordType.PLAN_DRAFT).type is RecordType.PLAN_DRAFT
    assert date(2027, 1, 15) == plan().milestones[0].due


async def test_plan_in_one_source_stays_there() -> None:
    from agentic_pm.adapters.multi import MultiTracker
    from agentic_pm.adapters.registry import _registered, register

    register("memory", lambda project, env: InMemoryTracker())
    try:
        c = TeamConfig.model_validate(
            {
                "project": {"leads": ["lea"], "control_plane_url": "https://pm.example.com"},
                "sources": {
                    "eng": {"tracker": "memory", "project": "acme/app", "allow_writes": True},
                    "client": {"tracker": "memory", "project": "client/site"},
                },
                "people": {"lea": {"channels": {"email": "lea@acme.test"}}},
            }
        )
    finally:
        _registered.pop("memory", None)
    eng, client = InMemoryTracker(signing_key=KEY), InMemoryTracker(signing_key=KEY)
    n = RecordingNotifier()
    g = Guard(c, MultiTracker(c, {"eng": eng, "client": client}), n, Signer(KEY))
    m = meta().model_copy(update={"actor": "lea", "source": "eng"})
    out = await g.propose_plan("eng", plan(), m)
    assert out.task is not None and out.task.ref.label == "eng#1"
    done = await g.decide_plan(token_from(n.sent[0].text), approve=True)
    assert done.status == "applied" and {r.source for r in done.created} == {"eng"}
    assert len(await eng.list_tasks("acme/app", include_closed=True)) == 5
    assert await client.list_tasks("client/site", include_closed=True) == []

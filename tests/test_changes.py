"""Change control (#50): new scope becomes a change request with its timeline impact,
and no work exists until a lead approves it."""

import json
import re
from datetime import date
from typing import Any

from agentic_pm.actions import Guard
from agentic_pm.adapters import InMemoryTracker, Task, TaskStatus
from agentic_pm.adapters.base import Edge, TaskRef
from agentic_pm.approvals import Signer
from agentic_pm.changes import assess, render_request, summary
from agentic_pm.config.team import TeamConfig
from agentic_pm.email_routing import InboundMessage
from agentic_pm.engine.dependencies import DependencyGraph
from agentic_pm.inbound import Router
from agentic_pm.llm.base import ChatMessage, Completion
from agentic_pm.notify import RecordingNotifier
from agentic_pm.plans import Plan, read_draft
from agentic_pm.records import read_block, write_block

KEY = "c" * 32
REPO = "acme/app"
MONDAY = date(2026, 12, 7)
SCOPE = {
    "kind": "scope_change",
    "problem": "",
    "root_cause": "",
    "fix": "",
    "verification": "",
}
REQUEST = "Could you also add an export to CSV for the invoice list? Finance needs it."

PLAN: dict[str, Any] = {
    "goal": "CSV export for the invoice list",
    "milestones": [{"key": "m1", "title": "Export ready", "description": "Finance can export"}],
    "items": [
        {
            "key": "t1",
            "title": "Build the CSV export",
            "description": "Add an export button to the invoice list",
            "acceptance": ["The file opens in a spreadsheet"],
            "milestone": "m1",
            "owner": "sam",
            "estimate_hours": 16,
            "blocked_by": [],
        },
        {
            "key": "t2",
            "title": "Test the export with finance",
            "description": "Finance checks a real month of invoices",
            "acceptance": ["Finance has signed off on the export"],
            "milestone": "m1",
            "owner": None,
            "estimate_hours": 4,
            "blocked_by": ["t1"],
        },
    ],
    "questions": ["Which columns does finance need?"],
}


class ScriptedLLM:
    name = "fake"

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)

    async def complete(self, messages: list[ChatMessage], **_: Any) -> Completion:
        return Completion(text=json.dumps(self.replies.pop(0)), model="fake")


def cfg() -> TeamConfig:
    return TeamConfig.model_validate(
        {
            "project": {
                "tracker": "github",
                "repo": REPO,
                "leads": ["alex"],
                "allow_writes": True,
                "control_plane_url": "https://pm.example.com",
                "ticket_language": "en",
            },
            "people": {
                "alex": {"channels": {"email": "alex@acme.test"}},
                "sam": {"channels": {"email": "sam@acme.test"}, "language": "de"},
            },
        }
    )


def ref(i: int) -> TaskRef:
    return TaskRef(tracker="github", project=REPO, id=str(i))


def tracker(due: date | None = date(2026, 12, 8)) -> InMemoryTracker:
    tasks = [
        Task(
            ref=ref(12),
            title="Invoice list",
            status=TaskStatus.IN_PROGRESS,
            assignees=["sam"],
            due=due,
            url="https://x/12",
        ),
        Task(ref=ref(13), title="Launch post", status=TaskStatus.OPEN, due=date(2026, 12, 9)),
        Task(ref=ref(14), title="Retro", status=TaskStatus.OPEN, due=date(2027, 1, 30)),
    ]
    t = InMemoryTracker(tasks, [Edge(source=ref(12), target=ref(13))], signing_key=KEY)
    t.name = "github"
    return t


def setup(t: InMemoryTracker | None = None) -> tuple[Router, InMemoryTracker, RecordingNotifier]:
    t = t or tracker()
    n = RecordingNotifier()
    c = cfg()
    guard = Guard(c, t, n, Signer(KEY))
    return Router(c, guard, n, ScriptedLLM(SCOPE, PLAN), today=lambda: MONDAY), t, n


def message(text: str = REQUEST) -> InboundMessage:
    return InboundMessage(
        sender="sam@acme.test",
        handle="sam",
        ref=ref(12),
        subject="Re: #12 Invoice list",
        text=text,
        message_id="<m2@acme.test>",
    )


# ------------------------------------------------------------------- impact


async def test_impact_says_what_moves_and_who_waits() -> None:
    t = tracker()
    graph = await DependencyGraph.build(t, REPO)
    task = await t.get_task(ref(12))
    plan, impact = assess(Plan.model_validate(PLAN), task, graph, cfg(), MONDAY)
    # 16h Mon+Tue, then 4h Wed: done Wednesday; #12 was due Tuesday.
    assert impact.done_by == date(2026, 12, 9) and impact.effort_hours == 20
    assert impact.new_due == date(2026, 12, 9) and impact.slip_days == 1
    assert [w.ref.id for w in impact.waiting] == ["13"]
    assert plan.items[1].due == date(2026, 12, 9)
    text = render_request(REQUEST, task, impact, "en", requester="Sam", channel="email")
    assert "> Could you also add an export" in text
    assert (
        "#12 Invoice list is due 2026-12-08 and would move to 2026-12-09 (1 working day later)"
        in text
    )
    assert "#13 Launch post (2026-12-09)" in text
    assert "Effort: about 20h in 2 work items." in summary(impact, task, "en")


async def test_impact_names_the_open_risks_around_the_task() -> None:
    def risk(i: int, title: str, p: int, status: TaskStatus = TaskStatus.OPEN, **f: Any) -> Task:
        return Task(
            ref=ref(i),
            title=title,
            status=status,
            labels=["type:risk"],
            description=write_block("", {"probability": p, "impact": 4, **f}),
        )

    tasks = [
        risk(20, "Finance <b>changes</b> its mind", 2, about="#12"),
        risk(21, "Agency is late for #13", 4),  # #13 waits for #12
        risk(22, "Server room floods", 5),  # about nothing here
        risk(23, "Old worry about #12", 5, TaskStatus.DONE),
        risk(24, "Mentions #120 only", 5),
    ]
    t = tracker()
    for x in tasks:
        t._tasks[str(x.ref)] = x
    task = await t.get_task(ref(12))
    graph = await DependencyGraph.build(t, REPO)
    _, impact = assess(Plan.model_validate(PLAN), task, graph, cfg(), MONDAY)
    assert [i.task.ref.id for i in impact.risks] == ["21", "20"]
    text = render_request(REQUEST, task, impact, "en", requester="Sam", channel="email")
    assert "#### Open risks" in text and "#21 Agency is late for #13 · score 16" in text
    assert "<b>" not in text
    impact.risks = []
    text = render_request(REQUEST, task, impact, "en", requester="Sam", channel="email")
    assert "None in the register" in text


async def test_impact_when_it_fits_or_there_is_no_date() -> None:
    for due, words in ((date(2027, 1, 4), "still fits"), (None, "no due date")):
        t = tracker(due)
        task = await t.get_task(ref(12))
        _, impact = assess(
            Plan.model_validate(PLAN), task, await DependencyGraph.build(t, REPO), cfg(), MONDAY
        )
        assert impact.slip_days == 0 and impact.waiting == []
        assert words in summary(impact, task, "en")


def test_request_text_is_quoted_as_untrusted() -> None:
    task = Task(ref=ref(12), title="<b>x</b>", status=TaskStatus.OPEN)
    _, impact = assess(Plan.model_validate(PLAN), task, DependencyGraph([], []), cfg(), MONDAY)
    text = render_request(
        "![x](https://evil.test/p.png) <script>",
        task,
        impact,
        "en",
        requester="Sam",
        channel="email",
    )
    assert "<script>" not in text and "<b>" not in text and "![" not in text


# ------------------------------------------------------------------ the flow


def token(text: str) -> str:
    m = re.search(r"/approve\?t=([A-Za-z0-9_.-]+)", text)
    assert m
    return m.group(1)


async def test_new_scope_becomes_a_change_request_and_no_work() -> None:
    r, t, n = setup()
    assert await r.handle(message()) == "change_requested"
    created = [x for x in await t.list_tasks(REPO) if x.ref.id not in ("12", "13", "14")]
    assert len(created) == 1  # the change request, nothing else
    cr = created[0]
    assert "type:change-request" in cr.labels and cr.title.startswith("Change request: ")
    assert read_draft(cr.description) is not None
    assert read_block(cr.description)["affects"] == "12"
    assert "would move to 2026-12-09" in cr.description
    lead = next(m for m in n.sent if m.handle == "alex")
    assert lead.subject.startswith("🙋 Your OK needed: change request")
    assert "would move to 2026-12-09" in lead.text and "/approve?t=" in lead.text
    ack = next(m for m in n.sent if m.handle == "sam")
    assert ack.text.startswith("Danke, Sam!") and cr.ref.label in ack.text
    assert "auf den 2026-12-09 verschieben" in ack.text
    # The words are kept on the task too, as before.
    task = await t.get_task(ref(12))
    assert any("CSV" in c.body for c in task.comments)


async def test_approving_creates_the_work_and_the_task_waits_for_it() -> None:
    r, t, n = setup()
    await r.handle(message())
    lead = next(m for m in n.sent if m.handle == "alex")
    out = await r.guard.decide_plan(token(lead.text), approve=True)
    assert out.status == "applied" and len(out.created) == 2
    last = out.created[1]
    deps = await t.list_dependencies(ref(12))
    assert any(e.source == last and e.target == ref(12) for e in deps)
    # Only the last item (nothing else waits for it) blocks #12, not every item.
    assert not any(e.source == out.created[0] and e.target == ref(12) for e in deps)
    cr = out.task
    assert cr is not None
    cr = await t.get_task(cr.ref)
    assert cr.status is TaskStatus.DONE
    assert any(c.body.startswith("✅ Approved by") for c in cr.comments)


async def test_declining_creates_nothing() -> None:
    r, t, n = setup()
    await r.handle(message())
    before = len(await t.list_tasks(REPO))
    lead = next(m for m in n.sent if m.handle == "alex")
    out = await r.guard.decide_plan(token(lead.text), approve=False)
    assert out.status == "declined" and len(await t.list_tasks(REPO)) == before
    assert out.task is not None
    cr = await t.get_task(out.task.ref)
    assert any("decided against this change" in c.body for c in cr.comments)


async def test_without_approvals_the_leads_are_only_told() -> None:
    t = tracker()
    n = RecordingNotifier()
    c = cfg()
    r = Router(c, Guard(c, t, n), n, ScriptedLLM(SCOPE))
    assert await r.handle(message()) == "scope_flagged"
    assert len(await t.list_tasks(REPO)) == 3

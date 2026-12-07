"""WBS generator (#48): goal → checked plan → schedule → one draft for the leads."""

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from agentic_pm.actions import Guard
from agentic_pm.adapters import InMemoryTracker, Task, TaskStatus
from agentic_pm.adapters.base import AuditMeta, Channel, TaskRef
from agentic_pm.approvals import Signer
from agentic_pm.cli import main
from agentic_pm.config.team import TeamConfig
from agentic_pm.email_routing import InboundMessage
from agentic_pm.inbound import Router
from agentic_pm.llm.base import ChatMessage, Completion
from agentic_pm.notify import RecordingNotifier
from agentic_pm.plans import Plan, read_draft
from agentic_pm.wbs import (
    check_plan,
    extract_goal_command,
    generate_wbs,
    goal_of,
    schedule_plan,
    skeleton_plan,
)

KEY = "w" * 32
REPO = "acme/app"
FRIDAY = date(2026, 12, 4)
GOAL = "We need a printed flyer for the open day: design it, have it reviewed and print it."

GOOD: dict[str, Any] = {
    "goal": "Printed flyer for the open day",
    "milestones": [{"key": "m1", "title": "Flyer printed", "description": "Ready to hand out"}],
    "items": [
        {
            "key": "t1",
            "title": "Design the flyer",
            "description": "Draft the layout and the text for the flyer",
            "acceptance": ["The draft is shared with the team"],
            "milestone": "m1",
            "owner": "sam",
            "estimate_hours": 16,
            "blocked_by": [],
        },
        {
            "key": "t2",
            "title": "Review the flyer",
            "description": "The board checks the text and the layout",
            "acceptance": ["The board has signed off on the flyer"],
            "milestone": "m1",
            "owner": None,
            "estimate_hours": 4,
            "blocked_by": ["t1"],
        },
        {
            "key": "t3",
            "title": "Print the flyer",
            "description": "Order the copies from the print shop",
            "acceptance": ["The copies are delivered to the office"],
            "milestone": "m1",
            "owner": "sam",
            "estimate_hours": 2,
            "blocked_by": ["t2"],
        },
        {
            "key": "t4",
            "title": "Book a stand",
            "description": "Reserve a stand for the open day",
            "acceptance": ["The stand is confirmed by the organisers"],
            "milestone": "m1",
            "owner": "lea",
            "estimate_hours": 1,
            "blocked_by": [],
        },
    ],
    "questions": ["How many copies should be printed?"],
}


def good(**over: Any) -> dict[str, Any]:
    return {**json.loads(json.dumps(GOOD)), **over}


class ScriptedLLM:
    """Answers with the next scripted reply and keeps the prompts it was sent."""

    name = "fake"

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.prompts: list[list[ChatMessage]] = []

    async def complete(self, messages: list[ChatMessage], **_: Any) -> Completion:
        self.prompts.append(messages)
        reply = self.replies.pop(0)
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return Completion(text=text, model="fake")


def cfg(allow_writes: bool = True, **project: Any) -> TeamConfig:
    return TeamConfig.model_validate(
        {
            "project": {
                "tracker": "github",
                "repo": REPO,
                "leads": ["lea"],
                "allow_writes": allow_writes,
                "control_plane_url": "https://pm.example.com",
                "ticket_language": "en",
                **project,
            },
            "people": {
                "lea": {"channels": {"email": "lea@acme.test"}},
                "sam": {"channels": {"email": "sam@acme.test"}, "language": "de"},
            },
        }
    )


def setup(
    c: TeamConfig | None = None, tracker: InMemoryTracker | None = None
) -> tuple[Guard, InMemoryTracker, RecordingNotifier]:
    t = tracker or InMemoryTracker(signing_key=KEY)
    n = RecordingNotifier()
    return Guard(c or cfg(), t, n, Signer(KEY)), t, n


# ---------------------------------------------------------------------- guard


def test_a_good_plan_passes_the_guard() -> None:
    plan = Plan.model_validate(good())
    assert check_plan(plan, goal_text=GOAL, ticket_language="en", valid_owners={"sam", "lea"}) == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (
            lambda d: d.update(milestones=[]) or [i.update(milestone=None) for i in d["items"]],
            "no milestones",
        ),
        (lambda d: d["items"][0].update(estimate_hours=400), "implausible"),
        (lambda d: d["items"][0].update(estimate_hours=None), "implausible"),
        (lambda d: d["items"][1].update(owner="ghost"), "invented owners: ghost"),
        (lambda d: d["items"][1].update(description="Same as #77"), "invented ticket ids"),
        (lambda d: d["items"][2].update(milestone=None), "items without milestone: t3"),
    ],
)
def test_the_guard_names_what_is_wrong(change: Any, problem: str) -> None:
    data = good()
    change(data)
    plan = Plan.model_validate(data)
    problems = check_plan(plan, goal_text=GOAL, ticket_language="en", valid_owners={"sam", "lea"})
    assert any(problem in p for p in problems), problems


def test_ticket_ids_from_the_goal_are_fine() -> None:
    data = good()
    data["items"][1]["description"] = "Same layout as #77"
    plan = Plan.model_validate(data)
    assert check_plan(plan, goal_text=GOAL + " Like #77.", ticket_language="en") == []


def test_the_guard_wants_the_ticket_language() -> None:
    plan = Plan.model_validate(good())
    problems = check_plan(plan, goal_text=GOAL, ticket_language="de")
    assert "written in en, expected de" in problems


def test_skeleton_plan_is_valid_in_every_language() -> None:
    for lang in ("en", "de"):
        plan = skeleton_plan("  Ein  Ziel ", lang)
        assert plan.goal == "Ein Ziel" and len(plan.questions) == 3 and plan.milestones
    assert skeleton_plan("", "en").goal == "New project"


# ----------------------------------------------------------------- generation


async def test_a_good_answer_is_used_as_is() -> None:
    llm = ScriptedLLM(good())
    wbs = await generate_wbs(llm, GOAL, ticket_language="en", valid_owners={"sam", "lea"})
    assert not wbs.skeleton and [i.key for i in wbs.plan.items] == ["t1", "t2", "t3", "t4"]


async def test_a_bad_answer_is_retried_with_what_was_wrong() -> None:
    bad = good()
    bad["items"][1]["owner"] = "ghost"
    llm = ScriptedLLM(bad, good())
    wbs = await generate_wbs(llm, GOAL, ticket_language="en", valid_owners={"sam", "lea"})
    assert not wbs.skeleton
    assert "invented owners: ghost" in llm.prompts[1][0].content


async def test_broken_answers_fall_back_to_a_skeleton_with_questions() -> None:
    cyclic = good()
    cyclic["items"][0]["blocked_by"] = ["t3"]
    llm = ScriptedLLM("not json", cyclic)
    wbs = await generate_wbs(llm, GOAL, ticket_language="en")
    assert wbs.skeleton and wbs.problems and wbs.plan.questions
    assert "cycle" in wbs.problems[0]


async def test_without_a_model_there_is_a_skeleton() -> None:
    wbs = await generate_wbs(None, GOAL, ticket_language="de")
    assert wbs.skeleton and wbs.plan.items[0].key == "clarify"


# ------------------------------------------------------------------- schedule


def test_schedule_follows_dependencies_and_skips_weekends() -> None:
    plan = Plan.model_validate(good())
    s = schedule_plan(plan, FRIDAY)
    due = {i.key: i.due for i in s.plan.items}
    # t1: 16h = 2 days from Friday → Fri + Mon; t2 Tue; t3 Wed; t4 alone on Friday.
    assert due == {
        "t1": date(2026, 12, 7),
        "t2": date(2026, 12, 8),
        "t3": date(2026, 12, 9),
        "t4": FRIDAY,
    }
    assert s.critical_path == ["t1", "t2", "t3"]
    assert s.project_end == date(2026, 12, 9) and s.float_days["t4"] == 3
    assert s.plan.milestones[0].due == date(2026, 12, 9)


def test_schedule_flags_collisions_with_existing_work() -> None:
    from agentic_pm.engine.dependencies import DependencyGraph

    busy = Task(
        ref=TaskRef(tracker="memory", project=REPO, id="9"),
        title="Annual report",
        status=TaskStatus.OPEN,
        assignees=["sam"],
        due=date(2026, 12, 7),
        estimate_hours=16,
    )
    graph = DependencyGraph([busy], [])
    s = schedule_plan(Plan.model_validate(good()), FRIDAY, existing_graph=graph, cfg=cfg())
    assert [c.login for c in s.collisions] == ["sam"]
    titles = {t.title for t in s.collisions[0].tasks}
    assert {"Annual report", "Design the flyer"} <= titles


def test_collisions_without_the_plan_are_not_the_drafts_business() -> None:
    from agentic_pm.engine.dependencies import DependencyGraph

    busy = [
        Task(
            ref=TaskRef(tracker="memory", project=REPO, id=str(i)),
            title=f"Old {i}",
            status=TaskStatus.OPEN,
            assignees=["ben"],
            due=FRIDAY,
            estimate_hours=16,
        )
        for i in (1, 2)
    ]
    s = schedule_plan(Plan.model_validate(good()), FRIDAY, existing_graph=DependencyGraph(busy, []))
    assert s.collisions == []


# ------------------------------------------------------------------- commands


@pytest.mark.parametrize(
    ("subject", "text", "goal"),
    [
        ("Hi", "/plan A flyer", "A flyer"),
        ("Hi", "plan: A flyer", "A flyer"),
        ("Plan: A flyer", "500 copies", "A flyer\n\n500 copies"),
        ("Re: Plan: A flyer", "Thanks", None),
        ("Hi", "Can you plan this?", None),
        ("Hi", "/planet", None),
    ],
)
def test_plan_requests_are_recognised(subject: str, text: str, goal: str | None) -> None:
    assert goal_of(subject, text) == goal
    assert extract_goal_command("  /PLAN  x ") == "x"


# --------------------------------------------------------- draft and propose


def message(text: str, *, handle: str = "sam", ref: TaskRef | None = None) -> InboundMessage:
    return InboundMessage(
        sender=f"{handle}@acme.test",
        handle=handle,
        ref=ref,
        subject="Flyer",
        text=text,
        message_id="<m1@acme.test>",
    )


async def test_plan_from_email_writes_one_draft_and_answers_with_questions() -> None:
    guard, tracker, n = setup()
    router = Router(guard.cfg, guard, n, ScriptedLLM(good()))
    assert await router.handle(message(f"/plan {GOAL}")) == "plan_drafted"
    drafts = [t for t in await tracker.list_tasks(REPO) if "type:plan-draft" in t.labels]
    assert len(drafts) == 1
    plan = read_draft(drafts[0].description)
    assert plan is not None and plan.items[0].due is not None
    to_lea = [m for m in n.sent if m.handle == "lea"]
    to_sam = [m for m in n.sent if m.handle == "sam"]
    assert len(to_lea) == 1 and "/approve?t=" in to_lea[0].text
    assert len(to_sam) == 1  # one reply: the ack with the open questions in it
    assert "Danke, Sam" in to_sam[0].text and "How many copies" in to_sam[0].text
    assert to_sam[0].in_reply_to == "<m1@acme.test>"
    # Nothing but the draft exists before a lead approves.
    assert len(await tracker.list_tasks(REPO)) == 1


async def test_without_a_model_the_draft_is_a_skeleton() -> None:
    guard, _, n = setup()
    router = Router(guard.cfg, guard, n, None)
    assert await router.handle(message(f"/plan {GOAL}")) == "plan_skeleton"
    reply = next(m for m in n.sent if m.handle == "sam")
    # The ack is in Sam's language; the questions are the draft's, in the ticket language.
    assert reply.text.startswith("Danke, Sam!") and "fixed date" in reply.text


async def test_plan_needs_writes() -> None:
    t = InMemoryTracker(signing_key=KEY)
    t.capabilities = t.capabilities.model_copy(update={"writes": False})
    guard, _, n = setup(cfg(allow_writes=False), t)
    router = Router(guard.cfg, guard, n, ScriptedLLM(good()))
    assert await router.handle(message(f"/plan {GOAL}")) == "writes_disabled"
    assert [m.handle for m in n.sent] == ["sam"]


async def test_plan_with_several_sources_needs_to_know_which() -> None:
    c = TeamConfig.model_validate(
        {
            "project": {"leads": ["lea"], "allow_writes": True, "ticket_language": "en"},
            "sources": {
                "web": {"tracker": "github", "project": "acme/web", "isolation": "open"},
                "ops": {"tracker": "github", "project": "acme/ops", "isolation": "open"},
            },
            "people": {
                "lea": {"channels": {"email": "lea@acme.test"}},
                "sam": {"channels": {"email": "sam@acme.test"}},
            },
        }
    )
    guard, _, n = setup(c)
    router = Router(c, guard, n, ScriptedLLM(good()))
    assert await router.handle(message(f"/plan {GOAL}")) == "plan_which_source"
    assert "which project" in n.sent[0].text


async def test_collisions_become_open_questions_on_the_draft() -> None:
    from agentic_pm.adapters.base import NewTask
    from agentic_pm.wbs import draft_and_propose

    guard, tracker, n = setup()
    meta = AuditMeta(actor="sam", channel=Channel.EMAIL, reason="r")
    await tracker.create_task(
        REPO,
        NewTask(title="Annual report", assignees=["sam"], due=date(2026, 12, 7), estimate_hours=16),
        meta,
    )
    _, _, out = await draft_and_propose(guard, ScriptedLLM(good()), GOAL, meta, today=FRIDAY)
    assert out.task is not None and "type:plan-draft" in out.task.labels
    plan = read_draft(out.task.description)
    assert plan is not None
    assert any("Sam would have more work due" in q for q in plan.questions), plan.questions
    sponsor = [m for m in n.sent if m.handle == "sam"]
    assert sponsor and "Ein paar Antworten" in sponsor[0].text


# ------------------------------------------------------------------------ CLI


def test_cli_previews_a_plan_without_writing(tmp_path: Path, capsys: Any) -> None:
    goal = tmp_path / "goal.md"
    goal.write_text(GOAL, encoding="utf-8")
    rc = main(["plan", "--demo", "--no-llm", "--from", str(goal), "--date", "2026-12-04"])
    out = capsys.readouterr().out
    assert rc == 0 and "agent-pm-plan" in out and "preview only" in out
    assert "critical path: clarify" in out

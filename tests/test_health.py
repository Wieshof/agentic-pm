"""Monthly health check (#54): RAG per area with reasons, decisions, no people."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

from agentic_pm import health, quality, raid
from agentic_pm.adapters import InMemoryTracker, Task, TaskStatus
from agentic_pm.adapters.base import AuditMeta, Channel, Comment, TaskRef
from agentic_pm.audit import render_audit_footer
from agentic_pm.baselines import Slip
from agentic_pm.config.team import TeamConfig
from agentic_pm.engine.dependencies import DependencyGraph
from agentic_pm.knowledge import HOWTO_MARKERS
from agentic_pm.records import write_block
from agentic_pm.runtime import build_runtime

KEY = "h" * 32
REPO = "acme/app"
TODAY = date(2026, 12, 7)


def cfg() -> TeamConfig:
    return TeamConfig.model_validate(
        {
            "project": {
                "tracker": "github",
                "repo": REPO,
                "leads": ["alex"],
                "allow_writes": True,
                "ticket_language": "en",
            },
            "people": {
                "alex": {"channels": {"email": "alex@acme.test"}},
                "sam": {"channels": {"email": "sam@acme.test"}},
            },
        }
    )


def ref(i: int) -> TaskRef:
    return TaskRef(tracker="github", project=REPO, id=str(i))


def done(i: int, due: date | None, finished: date, comments: list[str] | None = None) -> Task:
    return Task(
        ref=ref(i),
        title=f"Work {i}",
        status=TaskStatus.DONE,
        due=due,
        assignees=["sam"],
        updated_at=datetime(finished.year, finished.month, finished.day, 12, tzinfo=UTC),
        comments=[
            Comment(author="agent-pm", body=b, created_at=datetime.now(UTC)) for b in comments or []
        ],
    )


def item(i: int, score: tuple[int, int], **fields: Any) -> raid.RaidItem:
    p, imp = score
    t = Task(
        ref=ref(i),
        title=f"Risk {i}",
        status=TaskStatus.OPEN,
        labels=["type:risk"],
        assignees=fields.pop("assignees", []),
        description=write_block("", {"probability": p, "impact": imp, **fields}),
    )
    parsed = raid.parse(t, cfg())
    assert parsed is not None
    return parsed


def area(report: health.Report, key: str) -> health.Area:
    return next(a for a in report.areas if a.key == key)


# -------------------------------------------------------------------- rules


def test_a_calm_month_is_green() -> None:
    inp = health.Inputs(
        finished=[done(1, TODAY, TODAY - timedelta(days=3))],
        howtos=1,
        slips=[Slip(milestone="Beta", planned=TODAY, forecast=TODAY, days=0)],
        baseline=TODAY - timedelta(days=20),
        milestones=[quality.Milestone(name="Beta", met=2, criteria=2, uat_done=1, uat=1)],
    )
    report = health.evaluate(inp, TODAY, "en")
    assert [a.rag for a in report.areas] == ["green"] * 5
    assert report.overall == "green" and report.decisions == []
    assert "100% finished on time (1 of 1 with a due date)" in area(report, "schedule").facts


def test_schedule_slips_and_late_work() -> None:
    late = [done(i, TODAY - timedelta(days=10), TODAY - timedelta(days=2)) for i in range(1, 4)]
    inp = health.Inputs(
        finished=[*late, done(9, TODAY, TODAY - timedelta(days=5))],
        slips=[Slip(milestone="Beta", planned=TODAY, forecast=TODAY + timedelta(days=9), days=9)],
        baseline=TODAY - timedelta(days=20),
    )
    report = health.evaluate(inp, TODAY, "en")
    s = area(report, "schedule")
    assert s.rag == "red"
    assert "Beta is 9 days behind the baseline" in s.reasons
    assert "only 25% finished on time" in s.reasons
    assert "Move the date of Beta, cut scope, or add help?" in report.decisions


def test_no_data_is_grey_not_green() -> None:
    report = health.evaluate(health.Inputs(), TODAY, "en")
    assert area(report, "schedule").rag == "grey" and area(report, "knowledge").rag == "grey"
    assert report.overall == "green"  # scope and risks: nothing going on


def test_scope_counts_changes_and_asks_for_decisions() -> None:
    def cr(i: int, status: TaskStatus, slip: int) -> Task:
        return Task(
            ref=ref(i),
            title=f"Change {i}",
            status=status,
            labels=["type:change-request"],
            description=write_block("", {"slip_days": slip, "effort_hours": 8, "raised": TODAY}),
        )

    inp = health.Inputs(
        changes=[cr(1, TaskStatus.DONE, 3), cr(2, TaskStatus.OPEN, 0), cr(3, TaskStatus.OPEN, 5)],
        declined={str(ref(3))},
        pending_plans=[Task(ref=ref(4), title="Plan draft: X", status=TaskStatus.OPEN)],
    )
    report = health.evaluate(inp, TODAY, "en")
    s = area(report, "scope")
    assert s.rag == "amber"
    assert s.facts[0] == "3 change requests: 1 approved, 1 declined, 1 waiting"
    assert "approved changes moved dates by 3 days" in s.reasons
    assert "Approve or decline the change request #2 Change 2" in report.decisions
    assert "Approve or decline the plan draft #4 Plan draft: X" in report.decisions


def test_risks_and_no_people_named() -> None:
    inp = health.Inputs(
        raid=[
            item(1, (5, 4), raised=TODAY - timedelta(days=20)),
            item(
                2,
                (2, 2),
                assignees=["sam"],
                review=TODAY - timedelta(days=1),
                raised=TODAY - timedelta(days=4),
            ),
        ]
    )
    report = health.evaluate(inp, TODAY, "en")
    r = area(report, "risks")
    assert r.rag == "red"  # a score of 20
    assert "average age 12 days, oldest 20 days" in r.facts
    assert "1 overdue for review" in r.reasons and "1 nobody owns" in r.reasons
    assert "Who owns #1 Risk 1?" in report.decisions
    _, text = health.render(report, "en", "Alex")
    assert "sam" not in text.lower()  # ADR-0004: about the work, never about people


def test_render_in_german() -> None:
    subject, text = health.render(health.evaluate(health.Inputs(), TODAY, "de"), "de", "Alex")
    assert subject == "🟢 Monatlicher Gesundheitscheck: im Plan"
    assert text.startswith("Hallo Alex") and "⚪ Zeitplan: noch nicht genug Daten" in text


# ------------------------------------------------------------------- gather


async def test_gather_reads_the_month_from_the_tracker() -> None:
    meta = AuditMeta(actor="alex", channel=Channel.WEB, reason="no")
    declined = f"🙅 Alex decided against this change.\n\n{render_audit_footer(meta, KEY)}"
    old = TODAY - timedelta(days=60)
    tasks = [
        done(1, TODAY, TODAY - timedelta(days=2), [f"{HOWTO_MARKERS[0]}\nRestart it."]),
        done(2, TODAY, TODAY - timedelta(days=1)),
        done(3, TODAY, old),  # outside the window
        Task(
            ref=ref(10),
            title="Change request: export",
            status=TaskStatus.OPEN,
            labels=["type:change-request"],
            description=write_block("", {"raised": TODAY - timedelta(days=3)}),
            comments=[Comment(author="agent-pm", body=declined, created_at=datetime.now(UTC))],
        ),
        Task(
            ref=ref(11),
            title="Change request: old",
            status=TaskStatus.DONE,
            labels=["type:change-request"],
            description=write_block("", {"raised": old}),
        ),
        Task(
            ref=ref(12), title="Plan draft: Y", status=TaskStatus.OPEN, labels=["type:plan-draft"]
        ),
    ]
    t = InMemoryTracker(tasks, signing_key=KEY)
    t.name = "github"
    graph = DependencyGraph([], [])
    inp = await health.gather(
        cfg(), t, graph, TODAY, "alex", raid_items=[], baselines={}, signing_key=KEY
    )
    assert [x.ref.id for x in inp.finished] == ["1", "2"] and inp.howtos == 1
    assert [c.ref.id for c in inp.changes] == ["10"] and inp.declined == {str(ref(10))}
    assert [p.ref.id for p in inp.pending_plans] == ["12"]


async def test_the_monthly_job_sends_one_report_per_lead() -> None:
    t = InMemoryTracker([done(1, TODAY, TODAY - timedelta(days=2))], signing_key=KEY)
    t.name = "github"
    rt = build_runtime(cfg(), t, env={"AGENT_PM_SIGNING_KEY": KEY}, dry_run=True, use_llm=False)
    rt.today = lambda: TODAY  # type: ignore[method-assign]
    assert await rt.run_once("monthly_health_check") == 1
    sent = rt.notifier.sent[0]  # type: ignore[attr-defined]
    assert sent.handle == "alex" and sent.subject.startswith("🟠 Monthly health check")
    assert "0 of 1 finished tasks got a how-to" in sent.text

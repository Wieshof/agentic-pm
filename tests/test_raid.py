"""RAID register (#49): records with scores, risks the agent proposes, and the lead views."""

from datetime import date, timedelta
from typing import Any

import pytest

from agentic_pm import raid
from agentic_pm.actions import Guard
from agentic_pm.adapters import InMemoryTracker, Task, TaskStatus
from agentic_pm.adapters.base import Edge, RecordType, TaskRef
from agentic_pm.approvals import Signer
from agentic_pm.briefs.digest import end_of_day, weekly_digest
from agentic_pm.briefs.morning import collect, render_text
from agentic_pm.config.team import TeamConfig
from agentic_pm.engine.dependencies import DependencyGraph
from agentic_pm.notify import RecordingNotifier
from agentic_pm.records import read_block, write_block
from agentic_pm.runtime import build_runtime

KEY = "r" * 32
REPO = "acme/app"
TODAY = date(2026, 12, 7)  # a Monday


def cfg(allow_writes: bool = True) -> TeamConfig:
    return TeamConfig.model_validate(
        {
            "project": {
                "tracker": "github",
                "repo": REPO,
                "leads": ["alex"],
                "allow_writes": allow_writes,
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


def record(i: int, kind: str = "risk", assignees: list[str] | None = None, **fields: Any) -> Task:
    return Task(
        ref=ref(i),
        title=f"Record {i}",
        status=TaskStatus.OPEN,
        labels=[f"type:{kind}"],
        assignees=assignees or [],
        description=write_block("Some words.", fields) if fields else "Some words.",
    )


def work() -> list[Task]:
    """#1 (overdue, sam) blocks #2 (due today, client-facing): #2 will be late."""
    return [
        Task(
            ref=ref(1),
            title="Supplier contract",
            status=TaskStatus.IN_PROGRESS,
            assignees=["sam"],
            due=TODAY - timedelta(days=2),
            estimate_hours=16,
        ),
        Task(
            ref=ref(2),
            title="Launch",
            status=TaskStatus.OPEN,
            assignees=["alex"],
            due=TODAY,
            client_facing=True,
        ),
    ]


def tracker(*extra: Task) -> InMemoryTracker:
    t = InMemoryTracker([*work(), *extra], [Edge(source=ref(1), target=ref(2))], signing_key=KEY)
    t.name = "github"
    return t


def guard(t: InMemoryTracker, c: TeamConfig | None = None) -> Guard:
    return Guard(c or cfg(), t, RecordingNotifier(), Signer(KEY))


# --------------------------------------------------------------------- model


def test_parse_reads_the_block_and_scores() -> None:
    item = raid.parse(
        record(
            9,
            probability=3,
            impact="4",
            mitigation="Second  quote",
            review=date(2026, 12, 1),
            raised="2026-12-07",
            trend=["2026-11-30:6", "junk", "2026-11-23:4"],
        ),
        cfg(),
    )
    assert item is not None and item.kind is RecordType.RISK
    assert item.score == 12 and item.mitigation == "Second quote"
    assert item.trend == [(date(2026, 11, 23), 4), (date(2026, 11, 30), 6)]
    assert item.escalating and item.unowned and item.review_due(TODAY) and item.new(TODAY)


@pytest.mark.parametrize(
    ("kind", "fields", "score"),
    [
        ("issue", {"impact": 3}, 15),  # an issue is already happening
        ("risk", {"impact": 3}, None),
        ("risk", {"probability": 9, "impact": 3}, None),  # outside 1..5: ignored
        ("risk", {"probability": True, "impact": 3}, None),
        ("assumption", {"probability": 2, "impact": 2}, 4),
    ],
)
def test_scores(kind: str, fields: dict[str, Any], score: int | None) -> None:
    item = raid.parse(record(9, kind, **fields), cfg())
    assert item is not None and item.score == score


def test_only_raid_records_are_items() -> None:
    assert raid.parse(record(9, "decision"), cfg()) is None
    assert raid.parse(work()[0], cfg()) is None


def test_work_graph_leaves_records_out() -> None:
    g = DependencyGraph([*work(), record(9)], [])
    assert set(raid.work_only(g, cfg()).tasks) == {str(ref(1)), str(ref(2))}


def test_lead_sections() -> None:
    items = [
        raid.parse(record(5, raised=TODAY, probability=2, impact=2), cfg()),
        raid.parse(
            record(6, assignees=["sam"], probability=4, impact=4, trend=["2026-11-30:8"]), cfg()
        ),
        raid.parse(record(7, raised="2026-11-01"), cfg()),
        raid.parse(record(8, assignees=["sam"], review="2026-12-01"), cfg()),
    ]
    sections = dict(raid.lead_sections([i for i in items if i], TODAY, "en", {"sam": "Sam"}))
    assert sections["🆕 New in the RAID register"] == ["#5 Record 5 · score 4 · nobody owns it"]
    assert sections["📈 Risks getting worse"] == ["#6 Record 6 · score 16 · Sam"]
    assert [x.split(" ·")[0] for x in sections["🙋 Risks and issues nobody owns"]] == [
        "#7 Record 7"
    ]
    assert sections["🔎 Overdue for review"] == ["#8 Record 8 · Sam · review 2026-12-01"]


# ------------------------------------------------------------------ proposing


async def test_the_agent_proposes_a_slip_once() -> None:
    t = tracker()
    g = guard(t)
    graph = await DependencyGraph.build(t, REPO)
    created = await raid.propose_risks(g, graph, [], [], TODAY)
    assert len(created) == 1
    risk = created[0]
    assert "type:risk" in risk.labels and risk.title.startswith("#2 Launch may slip by")
    block = read_block(risk.description)
    assert block["about"] == "#2" and block["signal"] == "slip:#1"
    assert (block["probability"], block["impact"]) == (4, 4)  # overdue blocker, client date
    assert block["raised"] == TODAY and block["review"] == TODAY + timedelta(days=7)
    # Seen again tomorrow: nothing new. Closed by someone: stays closed.
    existing = await raid.register(t, cfg(), include_closed=True)
    assert await raid.propose_risks(g, graph, [], existing, TODAY) == []
    closed = [
        i.model_copy(update={"task": i.task.model_copy(update={"status": TaskStatus.CLOSED})})
        for i in existing
    ]
    assert await raid.propose_risks(g, graph, [], closed, TODAY) == []


async def test_no_proposals_without_writes() -> None:
    t = tracker()
    t.capabilities = t.capabilities.model_copy(update={"writes": False})
    graph = await DependencyGraph.build(t, REPO)
    assert await raid.propose_risks(guard(t, cfg(False)), graph, [], [], TODAY) == []


async def test_proposals_are_capped() -> None:
    tasks = []
    edges = []
    for n in range(10):
        a, b = 100 + 2 * n, 101 + 2 * n
        tasks += [
            Task(ref=ref(a), title="A", status=TaskStatus.OPEN, due=TODAY - timedelta(days=1)),
            Task(ref=ref(b), title="B", status=TaskStatus.OPEN, due=TODAY),
        ]
        edges.append(Edge(source=ref(a), target=ref(b)))
    t = InMemoryTracker(tasks, edges, signing_key=KEY)
    t.name = "github"
    graph = await DependencyGraph.build(t, REPO)
    created = await raid.propose_risks(guard(t), graph, [], [], TODAY)
    assert len(created) == raid.MAX_PROPOSALS


# ------------------------------------------------------------- bookkeeping


async def test_hand_made_items_are_stamped_and_trends_recorded() -> None:
    t = tracker(record(9, probability=3, impact=3))
    g = guard(t)
    items = await raid.register(t, cfg())
    stamped = await raid.stamp_raised(g, items, TODAY)
    assert stamped[0].raised == TODAY
    assert read_block((await t.get_task(ref(9))).description)["raised"] == TODAY
    assert await raid.record_trend(g, stamped, TODAY) == 1
    assert read_block((await t.get_task(ref(9))).description)["trend"] == ["2026-12-07:9"]
    # Same week again: nothing more.
    again = await raid.register(t, cfg())
    assert await raid.record_trend(g, again, TODAY) == 0
    # Text around the block is untouched.
    assert (await t.get_task(ref(9))).description.startswith("Some words.")  # type: ignore[union-attr]


async def test_block_writes_are_for_records_only() -> None:
    t = tracker()
    with pytest.raises(ValueError, match="not a record"):
        await guard(t).update_block(ref(1), {"raised": TODAY}, _meta())


def _meta() -> Any:
    from agentic_pm.adapters.base import AuditMeta, Channel

    return AuditMeta(actor="agent", channel=Channel.SYSTEM, reason="test")


# -------------------------------------------------------------------- views


async def test_end_of_day_shows_raid_items() -> None:
    t = tracker(record(9, raised=TODAY, probability=4, impact=5))
    items = await raid.register(t, cfg())
    graph = raid.work_only(await DependencyGraph.build(t, REPO), cfg())
    note = await end_of_day(cfg(), t, graph, TODAY, "alex", items)
    assert note is not None
    assert "🆕 New in the RAID register" in note[1] and "#9 Record 9 · score 20" in note[1]


async def test_weekly_digest_shows_score_trends() -> None:
    t = tracker(record(9, probability=4, impact=4, trend=["2026-11-23:4", "2026-11-30:8"]))
    items = await raid.register(t, cfg())
    graph = raid.work_only(await DependencyGraph.build(t, REPO), cfg())
    _, text = await weekly_digest(cfg(), t, graph, TODAY, "alex", items)
    assert "📈 Risk scores this week" in text and "#9 Record 9: 4 → 8 → 16 ↑" in text


async def test_owners_see_their_reviews_in_the_brief() -> None:
    t = tracker(record(9, assignees=["sam"], review="2026-12-07", probability=2, impact=2))
    items = await raid.register(t, cfg())
    graph = raid.work_only(await DependencyGraph.build(t, REPO), cfg())
    data = await collect(cfg(), "sam", t, TODAY, graph, items)
    assert [i.task.ref.id for i in data.raid_review] == ["9"]
    assert "🔎 Deine Risiken zum erneuten Ansehen" in render_text(data)
    other = await collect(cfg(), "alex", t, TODAY, graph, items)
    assert other.raid_review == []


async def test_end_of_day_job_proposes_stamps_and_reports() -> None:
    t = tracker(record(9, probability=2, impact=3))
    rt = build_runtime(cfg(), t, env={"AGENT_PM_SIGNING_KEY": KEY}, dry_run=True, use_llm=False)
    rt.today = lambda: TODAY  # type: ignore[method-assign]
    assert await rt.run_once("end_of_day") == 1
    note = rt.notifier.sent[0].text  # type: ignore[attr-defined]
    assert "#2 Launch may slip" in note and "#9 Record 9" in note
    # The risk records don't show up as overdue work.
    assert "Overdue and nobody owns it" not in note
    # Tomorrow nothing is new any more, and nothing is proposed twice.
    rt.today = lambda: TODAY + timedelta(days=1)  # type: ignore[method-assign]
    risks = [x for x in await t.list_tasks(REPO) if "type:risk" in x.labels]
    await rt.run_once("end_of_day")
    assert len([x for x in await t.list_tasks(REPO) if "type:risk" in x.labels]) == len(risks)


async def test_github_rewrites_only_the_block() -> None:
    import json

    import httpx

    from agentic_pm.adapters.github import GitHubAdapter

    body = "Words stay.\n\n```agent-pm\nprobability: 2\n```\n\nMore words."
    sent: list[Any] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "PATCH":
            sent.append(json.loads(req.content))
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            json={
                "number": 9,
                "id": 1009,
                "title": "Risk",
                "state": "open",
                "labels": [{"name": "type:risk"}],
                "assignees": [],
                "body": body,
                "html_url": "https://github.test/acme/app/issues/9",
            },
        )

    gh = GitHubAdapter(
        token="t",
        api_url="https://gh.test",
        transport=httpx.MockTransport(handler),
        allow_writes=True,
        signing_key=KEY,
        project=REPO,
    )
    task = await gh.update_block(ref(9), {"raised": TODAY}, _meta())
    assert len(sent) == 1
    new = sent[0]["body"]
    assert new.startswith("Words stay.") and new.endswith("More words.")
    assert read_block(new) == {"probability": 2, "raised": TODAY}
    assert read_block(task.description)["raised"] == TODAY
    # Nothing to change: no request.
    body = new
    await gh.update_block(ref(9), {"raised": TODAY}, _meta())
    assert len(sent) == 1

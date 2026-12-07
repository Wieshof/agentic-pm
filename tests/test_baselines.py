"""Baselines (#52): snapshot by pull request, critical path and float, slippage."""

import base64
import json
import re
from datetime import date, timedelta
from typing import Any

import httpx

from agentic_pm import baselines
from agentic_pm.actions import Guard
from agentic_pm.adapters import InMemoryTracker, Task, TaskStatus
from agentic_pm.adapters.base import AuditMeta, Channel, Edge, TaskRef
from agentic_pm.adapters.github import GitHubAdapter
from agentic_pm.approvals import Signer
from agentic_pm.briefs.digest import weekly_digest
from agentic_pm.cli import main
from agentic_pm.config.team import TeamConfig
from agentic_pm.engine.dependencies import DependencyGraph
from agentic_pm.notify import RecordingNotifier
from agentic_pm.plans import Plan

KEY = "b" * 32
REPO = "acme/app"
TODAY = date(2026, 12, 7)  # Monday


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
            "people": {"alex": {"channels": {"email": "alex@acme.test"}}},
        }
    )


def ref(i: int) -> TaskRef:
    return TaskRef(tracker="github", project=REPO, id=str(i))


def task(i: int, due: date | None, milestone: str | None = "Beta", **kw: Any) -> Task:
    return Task(
        ref=ref(i), title=f"T{i}", status=TaskStatus.OPEN, due=due, milestone=milestone, **kw
    )


def chain() -> tuple[list[Task], list[Edge]]:
    """#1 → #2 → #3 (tight), and #4 alone with room to spare."""
    tasks = [
        task(1, TODAY),
        task(2, TODAY + timedelta(days=1)),
        task(3, TODAY + timedelta(days=2)),
        task(4, TODAY + timedelta(days=10), milestone="GA"),
    ]
    edges = [Edge(source=ref(1), target=ref(2)), Edge(source=ref(2), target=ref(3))]
    return tasks, edges


def meta() -> AuditMeta:
    return AuditMeta(actor="alex", channel=Channel.SYSTEM, reason="Plan approved")


# --------------------------------------------------------- critical path / float


def test_float_and_critical_path() -> None:
    g = DependencyGraph(*chain())
    floats = g.float_days(TODAY)
    assert floats[str(ref(1))] == 0 and floats[str(ref(3))] == 0
    assert floats[str(ref(4))] == 10
    assert [t.ref.id for t in g.critical_path(TODAY)] == ["1", "2", "3"]


def test_float_goes_negative_when_late() -> None:
    tasks, edges = chain()
    tasks[1] = task(2, TODAY)  # #2 can't finish the same day #1 does
    g = DependencyGraph(tasks, edges)
    assert g.float_days(TODAY)[str(ref(1))] < 0
    assert [t.ref.id for t in g.critical_path(TODAY)][-1] in ("2", "3")


def test_no_dates_no_path() -> None:
    g = DependencyGraph([task(1, None)], [])
    assert g.critical_path(TODAY) == [] and g.float_days(TODAY) == {}


# ---------------------------------------------------------------- snapshot


def test_take_snapshots_dated_work_and_milestones() -> None:
    tasks, edges = chain()
    b = baselines.take(DependencyGraph([*tasks, task(9, None)], edges), TODAY, None, "why")
    assert [i.id for i in b.items] == ["1", "2", "3", "4"]  # #9 has no date
    assert b.milestones == {"Beta": TODAY + timedelta(days=2), "GA": TODAY + timedelta(days=10)}
    assert b.path == ".agent-pm/baselines/2026-12-07.json"
    assert baselines.Baseline.model_validate_json(b.to_json()) == b


async def test_latest_reads_only_what_was_merged() -> None:
    t = InMemoryTracker(signing_key=KEY)
    assert await baselines.latest(t, REPO) is None
    tasks, edges = chain()
    graph = DependencyGraph(tasks, edges)
    pr = await baselines.propose(cfg(), t, graph, None, TODAY, meta())
    assert pr is not None and pr.branch.startswith("agent-pm/baseline-2026-12-07-")
    assert await baselines.latest(t, REPO) is None  # not merged yet: doesn't count
    t.merge_pull_request(pr.number)
    found = await baselines.latest(t, REPO)
    assert found is not None and found.milestones["Beta"] == TODAY + timedelta(days=2)


async def test_a_broken_newest_baseline_falls_back_to_the_one_before() -> None:
    t = InMemoryTracker(signing_key=KEY)
    tasks, edges = chain()
    good = baselines.take(DependencyGraph(tasks, edges), TODAY, None, "ok")
    t._files[REPO] = {  # what people merged
        good.path: good.to_json(),
        ".agent-pm/baselines/2026-12-09.json": "{ not json",
        ".agent-pm/baselines/notes.md": "hello",
    }
    found = await baselines.latest(t, REPO)
    assert found is not None and found.taken == TODAY


def test_slippage_per_milestone() -> None:
    tasks, edges = chain()
    agreed = baselines.take(DependencyGraph(tasks, edges), TODAY, None, "ok")
    later = [task(1, TODAY + timedelta(days=3)), task(2, TODAY + timedelta(days=4))]
    # #3 is done (not in the open graph any more); GA has nothing open: done.
    slips = baselines.slippage(agreed, DependencyGraph(later, [edges[0]]), TODAY)
    by = {s.milestone: s for s in slips}
    assert by["Beta"].days == 2 and by["Beta"].forecast == TODAY + timedelta(days=4)
    assert by["GA"].forecast is None
    heading, lines = baselines.render_slips(slips, agreed, "en")
    assert heading == "📐 Against the baseline of 2026-12-07"
    assert lines == [
        "Beta: planned 2026-12-09, now 2026-12-11 (2 days later)",
        "GA: done (planned 2026-12-17)",
    ]


# --------------------------------------------------------------- approval flow


async def test_approving_a_plan_proposes_a_baseline() -> None:
    t = InMemoryTracker(signing_key=KEY)
    t.name = "github"
    n = RecordingNotifier()
    guard = Guard(cfg(), t, n, Signer(KEY))
    plan = Plan.model_validate(
        {
            "goal": "Beta",
            "milestones": [{"key": "m1", "title": "Beta"}],
            "items": [
                {"key": "i1", "title": "Build", "milestone": "m1", "due": "2027-01-10"},
                {
                    "key": "i2",
                    "title": "Ship",
                    "milestone": "m1",
                    "due": "2027-01-15",
                    "blocked_by": ["i1"],
                },
            ],
        }
    )
    await guard.propose_plan(REPO, plan, meta())
    m = re.search(r"t=([A-Za-z0-9_.-]+)", n.sent[0].text)
    assert m
    out = await guard.decide_plan(m.group(1), approve=True)
    assert out.status == "applied"
    draft = await t.get_task(out.task.ref)  # type: ignore[union-attr]
    assert any("📐 New baseline proposed" in c.body for c in draft.comments)
    [(_pr, files, _)] = t._prs
    assert files[0].path.startswith(".agent-pm/baselines/")
    data = json.loads(files[0].content)
    assert {i["title"] for i in data["items"]} == {"Build", "Ship"}


async def test_weekly_digest_shows_critical_path_and_slippage() -> None:
    tasks, edges = chain()
    agreed = baselines.take(DependencyGraph(tasks, edges), TODAY - timedelta(days=7), None, "ok")
    agreed.milestones["Beta"] = TODAY  # agreed earlier than it now looks
    t = InMemoryTracker(tasks, edges)
    g = DependencyGraph(tasks, edges)
    _, text = await weekly_digest(cfg(), t, g, TODAY, "alex", [], {None: agreed})
    assert "🧵 Critical path: #1 T1 → #2 T2 → #3 T3 · no buffer" in text
    assert "Beta: planned 2026-12-07, now 2026-12-09 (2 days later)" in text
    assert "1 milestone(s) on track" in text


# --------------------------------------------------------------------- GitHub


async def test_github_reads_merged_files() -> None:
    content = baselines.take(DependencyGraph(*chain()), TODAY, None, "ok").to_json()

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/contents/.agent-pm/baselines"):
            return httpx.Response(
                200,
                json=[
                    {"type": "file", "path": ".agent-pm/baselines/2026-12-07.json"},
                    {"type": "dir", "path": ".agent-pm/baselines/old"},
                ],
            )
        if path.endswith("/contents/.agent-pm/baselines/2026-12-07.json"):
            encoded = base64.b64encode(content.encode()).decode()
            return httpx.Response(200, json={"encoding": "base64", "content": encoded})
        return httpx.Response(404, json={"message": "Not Found"})

    gh = GitHubAdapter(
        token="t",
        api_url="https://gh.test",
        transport=httpx.MockTransport(handler),
        signing_key=KEY,
        project=REPO,
    )
    found = await baselines.latest(gh, REPO)
    assert found is not None and found.taken == TODAY
    assert await gh.read_file(REPO, "missing.json") is None


def test_cli_preview(capsys: Any) -> None:
    assert main(["baseline", "--demo", "--date", "2026-11-13"]) == 0
    out = capsys.readouterr().out
    assert "no baseline yet" in out and "--propose" in out

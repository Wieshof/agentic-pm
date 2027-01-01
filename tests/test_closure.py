"""Quality and closure (#55): acceptance, tests, defects, lessons learned, the report."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
import pytest

from agentic_pm import closure, health, quality
from agentic_pm.actions import Guard
from agentic_pm.adapters import InMemoryTracker, Task, TaskStatus
from agentic_pm.adapters.base import AuditMeta, Channel, RepoFile, TaskPatch, TaskRef
from agentic_pm.adapters.github import GitHubAdapter
from agentic_pm.adapters.multi import MultiTracker
from agentic_pm.approvals import Signer
from agentic_pm.baselines import Baseline, BaselineItem
from agentic_pm.briefs.digest import weekly_digest
from agentic_pm.cli import main
from agentic_pm.commands import command_of, spoken
from agentic_pm.config.team import TeamConfig
from agentic_pm.email_routing import InboundMessage
from agentic_pm.engine.dependencies import DependencyGraph
from agentic_pm.inbound import Router
from agentic_pm.notify import RecordingNotifier
from agentic_pm.raid import register
from agentic_pm.records import write_block

KEY = "q" * 32
REPO = "acme/app"
TODAY = date(2026, 12, 7)
DONE, OPEN = TaskStatus.DONE, TaskStatus.OPEN
CRITERIA = "Intro\n\n**Acceptance criteria**\n- [x] Opens\n- [ ] Prints\n\nNotes\n- [ ] not one"


def cfg(**project: Any) -> TeamConfig:
    return TeamConfig.model_validate(
        {
            "project": {
                "tracker": "github",
                "repo": REPO,
                "leads": ["alex"],
                "allow_writes": True,
                "ticket_language": "en",
                **project,
            },
            "people": {
                "alex": {"channels": {"email": "alex@acme.test"}},
                "sam": {"channels": {"email": "sam@acme.test"}, "language": "de"},
            },
        }
    )


def ref(i: int) -> TaskRef:
    return TaskRef(tracker="github", project=REPO, id=str(i))


def at(days_ago: int) -> datetime:
    return datetime.combine(TODAY - timedelta(days=days_ago), time(12), UTC)


def task(i: int, status: TaskStatus = OPEN, *labels: str, **kw: Any) -> Task:
    opened, closed = kw.pop("opened", None), kw.pop("closed", None)
    return Task(
        ref=ref(i),
        title=kw.pop("title", f"Work {i}"),
        status=status,
        labels=list(labels),
        created_at=at(opened) if opened is not None else None,
        closed_at=at(closed) if closed is not None else None,
        **kw,
    )


class World:
    def __init__(self, *tasks: Task, **project: Any) -> None:
        self.cfg, self.n = cfg(**project), RecordingNotifier()
        self.t = InMemoryTracker(list(tasks), signing_key=KEY)
        self.t.name = "github"
        self.guard = Guard(self.cfg, self.t, self.n, Signer(KEY))
        self.router = Router(self.cfg, self.guard, self.n, None, today=lambda: TODAY)

    async def send(self, text: str, who: str = "alex", on: TaskRef | None = None) -> str:
        return await self.router.handle(
            InboundMessage(sender="x", handle=who, ref=on, subject="", text=text, message_id=None)
        )

    async def baseline(self, taken: date, items: list[tuple[int, date, str]]) -> None:
        b = Baseline(
            taken=taken,
            milestones={m: d for _, d, m in items},
            items=[
                BaselineItem(id=str(i), title=f"Work {i}", due=d, milestone=m) for i, d, m in items
            ],
        )
        pr = await self.t.open_pull_request(
            REPO,
            branch=f"b-{taken}",
            title="b",
            body="",
            files=[RepoFile(path=b.path, content=b.to_json())],
            meta=AuditMeta(actor="alex", channel=Channel.WEB, reason="x"),
        )
        self.t.merge_pull_request(pr.number)

    async def report(self, lang: str = "en") -> str:
        c = await closure.gather(self.cfg, self.t, None, TODAY, signing_key=KEY)
        return closure.render(c, lang)


# ------------------------------------------------------------------ quality


@pytest.mark.parametrize(
    ("text", "want"),
    [
        (CRITERIA, (1, 2)),
        ("## Abnahmekriterien:\n\n* [X] Öffnet sich\n  - [ ] auch am Handy\n", (1, 2)),
        ("**Acceptance criteria:**\n- [ ] a\n## Steps\n- [ ] b", (0, 1)),
        ("- [ ] a plain todo list", (0, 0)),
        ("We met the acceptance criteria\n- [ ] no", (0, 0)),
        (None, (0, 0)),
    ],
)
def test_criteria_are_the_boxes_under_their_heading(text: str | None, want: Any) -> None:
    assert quality.criteria(text) == want


def test_status_per_milestone() -> None:
    work = [
        task(1, DONE, milestone="Beta", description=CRITERIA, due=TODAY),
        task(2, OPEN, "UAT", milestone="Beta", due=TODAY + timedelta(days=2)),
        task(3, DONE, "uat", milestone="Beta"),
        task(4, DONE, "test", milestone="Beta"),
        task(5, OPEN, "bug", milestone="Beta"),
        task(6, OPEN),
        task(7, TaskStatus.CLOSED, "uat", milestone="Beta"),  # cancelled: doesn't count
        task(8, OPEN, "type:risk", milestone="Beta", description=CRITERIA),  # not work
    ]
    beta, rest = quality.by_milestone(quality.work_of(work, cfg()))
    assert quality.milestone_line(beta, "en") == (
        "Beta: 1 of 2 acceptance criteria met · tests 1 of 1 · UAT 1 of 2 · 1 open defect"
    )
    assert [t.ref.id for t in beta.unaccepted] == ["1"] and not beta.settled
    assert beta.due == TODAY + timedelta(days=2)
    assert rest.name is None and not rest.has_data


def test_defect_trend_from_dates() -> None:
    bugs = [
        task(1, OPEN, "bug", opened=40),
        task(2, DONE, "Bug", opened=35, closed=10),
        task(3, OPEN, "defect", "critical", opened=9),
        task(4, OPEN, "fehler", opened=3),
        task(5, OPEN, "bug", opened=0),
    ]
    d = quality.defects(bugs, TODAY)
    assert (d.open, d.total, d.urgent, d.opened, d.fixed) == (4, 5, 1, 3, 1)
    assert d.points == [2, 2, 2, 2, 4] and d.growth == 2
    assert "2 → 2 → 2 → 2 → 4 ↑ open over four weeks (3 new, 1 fixed)" in quality.defect_line(
        d, "en"
    )
    # One defect without a date: a count, but no made-up trend.
    d = quality.defects([*bugs, task(6, OPEN, "bug")], TODAY)
    assert d.points == [] and quality.defect_line(d, "de") == "5 offene Fehler"


async def test_weekly_digest_has_quality_only_while_something_is_left() -> None:
    w = World(task(1, DONE, milestone="Beta", description=CRITERIA), task(2, OPEN, "bug", opened=3))
    graph = await DependencyGraph.build(w.t, REPO)
    _, text = await weekly_digest(w.cfg, w.t, graph, TODAY, "alex")
    assert "🧪 Quality" in text and "every criterion is ticked: #1" in text
    assert "Defects: 0 → 0 → 0 → 0 → 1 ↑" in text
    w = World(task(1, DONE, milestone="Beta", description=CRITERIA.replace("[ ] P", "[x] P")))
    _, text = await weekly_digest(w.cfg, w.t, await DependencyGraph.build(w.t, REPO), TODAY, "alex")
    assert "🧪" not in text


# ------------------------------------------------------------- health check


async def checked(w: World) -> health.Report:
    inputs = await health.gather(
        w.cfg,
        w.t,
        await DependencyGraph.build(w.t, REPO),
        TODAY,
        "alex",
        raid_items=await register(w.t, w.cfg),
        baselines={},
        signing_key=KEY,
    )
    return health.evaluate(inputs, TODAY, "en")


def area(r: health.Report, key: str) -> health.Area:
    return next(a for a in r.areas if a.key == key)


async def test_health_check_reports_quality_and_resolved_risks() -> None:
    raised = write_block("", {"raised": TODAY - timedelta(days=14)})
    r = await checked(
        World(
            task(1, OPEN, "uat", milestone="Beta", due=TODAY - timedelta(days=1)),
            task(2, OPEN, "uat", milestone="Gamma", due=TODAY + timedelta(days=5)),
            task(3, OPEN, "uat", milestone="Later", due=TODAY + timedelta(days=50)),
            task(4, DONE, "type:risk", description=raised, closed=4),
            task(5, DONE, "type:issue", opened=40, closed=20),
            task(6, DONE, "type:risk", opened=90, closed=60),  # before this month
        )
    )
    q = area(r, "quality")
    assert q.rag == "red" and "has passed" in q.reasons[0] and "Gamma" in q.reasons[1]
    assert len(q.reasons) == 2
    assert any("open tests for Beta" in d for d in r.decisions)
    assert "RAID items resolved: 2, after 15 days on average" in area(r, "risks").facts


@pytest.mark.parametrize(("new", "rag"), [(0, "green"), (1, "amber"), (5, "red")])
async def test_more_open_defects_change_the_light(new: int, rag: str) -> None:
    old = task(1, OPEN, "bug", opened=60)
    r = await checked(World(old, *(task(10 + i, OPEN, "bug", opened=2) for i in range(new))))
    assert area(r, "quality").rag == rag


async def test_on_time_uses_the_finish_date_not_the_last_comment() -> None:
    t = task(1, DONE, due=TODAY - timedelta(days=5), closed=6, updated_at=at(1))
    assert "100% finished on time (1 of 1" in area(await checked(World(t)), "schedule").facts[0]


# ----------------------------------------------------------- lessons learned


def test_commands() -> None:
    assert command_of("", "/lessons") == ("lessons", "")
    assert command_of("", "/Abschlussbericht") == ("closure", "")
    assert spoken("Lessons learned, please.") == "/lessons"
    assert spoken("Abschluss der Tests ist am Freitag.") is None


async def test_everyone_is_asked_once_in_their_language() -> None:
    w = World()
    assert await w.send("/lessons") == "lessons_asked"
    (item,) = await w.t.list_tasks(REPO)
    assert item.labels == ["type:lessons"]
    asked = {m.handle: m for m in w.n.sent if m.ref is not None}
    assert set(asked) == {"alex", "sam"} and "nächstes Mal" in asked["sam"].text
    assert asked["sam"].ref == item.ref  # so a plain reply finds the item
    n = len(w.n.sent)
    assert await w.send("/lessons") == "lessons_running"
    assert len(w.n.sent) == n + 1 and len(await w.t.list_tasks(REPO)) == 1


async def test_answers_are_kept_and_reported_without_names() -> None:
    w = World()
    await w.send("/lessons")
    (item,) = await w.t.list_tasks(REPO)
    text = "Früher testen.\n<b>Weniger</b> Meetings."
    assert await w.send(text, "sam", item.ref) == "lesson_kept"
    assert "Danke" in w.n.sent[-1].text
    await w.t.add_comment(  # the agent's other comments aren't answers
        item.ref, "> quoted", AuditMeta(actor="sam", channel=Channel.EMAIL, reason="note")
    )
    report = await w.report()
    assert "- Früher testen.\n  &lt;b&gt;Weniger" in report and "quoted" not in report
    assert "sam" not in report.casefold()


async def test_a_pasted_comment_is_not_an_answer() -> None:
    w = World()
    await w.send("/lessons")
    (item,) = await w.t.list_tasks(REPO)
    w.t.signing_key = "x" * 32  # signed by someone else
    await closure.keep_lesson(
        w.guard, item, "Fake", AuditMeta(actor="sam", channel=Channel.EMAIL, reason="")
    )
    assert "Fake" not in await w.report()


async def test_answers_after_closing_are_not_lost_silently() -> None:
    w = World()
    await w.send("/lessons")
    (item,) = await w.t.list_tasks(REPO)
    await w.send("In time", "sam", item.ref)
    meta = AuditMeta(actor="alex", channel=Channel.WEB, reason="x")
    await w.t.update_fields(item.ref, TaskPatch(status=DONE), meta)
    assert await w.send("Zu spät", "sam", item.ref) == "lessons_closed"
    assert "nicht mehr aufgenommen" in w.n.sent[-1].text
    report = await w.report()  # what came before closing is still in the report
    assert "- In time" in report and "Zu spät" not in report


async def test_only_leads_can_start_it() -> None:
    w = World()
    assert await w.send("/lessons", "sam") == "leads_only"
    assert await w.send("/closure", "sam") == "leads_only"
    assert await w.t.list_tasks(REPO) == [] and w.t._prs == []


async def test_read_only_tracker_says_so() -> None:
    w = World()
    w.t.capabilities = w.t.capabilities.model_copy(update={"writes": False})
    assert await w.send("/lessons") == "writes_disabled"
    assert await w.send("/closure") == "closure_sent"  # the report itself needs no writes
    assert "# Closure report, 2026-12-07" in w.n.sent[-1].text


# ------------------------------------------------------------------- report


async def test_delivered_against_planned() -> None:
    d = TODAY - timedelta(days=30)
    w = World(
        task(1, DONE, milestone="Beta", closed=28, description=CRITERIA),
        task(2, DONE, milestone="Beta", closed=20),
        task(3, OPEN, milestone="Launch", title="Print <b>flyer</b>"),
        task(4, TaskStatus.CLOSED, milestone="Launch"),
        task(5, DONE, closed=3),  # never planned
        task(6, OPEN, "type:risk", description=write_block("", {"probability": 3, "impact": 4})),
        task(7, OPEN, "type:decision", title="Decision: no export"),
        task(8, OPEN, "type:change-request", title="Add fax"),
        task(9, DONE, "type:change-request"),
        task(10, DONE, "bug", closed=2),
    )
    first = [(1, d, "Beta"), (2, d, "Beta"), (3, d, "Launch"), (4, d, "Launch"), (99, d, "Launch")]
    await w.baseline(TODAY - timedelta(days=60), first)
    later = TODAY - timedelta(days=25)
    await w.baseline(TODAY - timedelta(days=40), [(1, d, "Beta"), (2, later, "Beta")])
    text = await w.report()
    assert "- Tasks: 4 finished, 1 still open, 1 cancelled" in text
    assert "planned 5, of these 2 finished, 1 still open, 2 dropped" in text
    assert "or without a date in it: 2" in text
    assert (
        f"**Beta:** planned {d}, later agreed {later}, "
        f"finished {TODAY - timedelta(days=20)} (5 days late)" in text
    )
    assert f"**Launch:** planned {d}, still open (tasks: 1)" in text
    assert "Change requests: 2 (1 approved, 0 declined, 1 still waiting)" in text
    assert "#1 Work 1 is finished, but not every acceptance criterion" in text
    assert "Defects: 1 reported, 1 fixed" in text
    assert "- #3 Print &lt;b&gt;flyer&lt;/b&gt; · 🙋 nobody owns this yet" in text
    assert "#6 Work 6 · score 12" in text and "#8 Add fax" in text and "#7 Decision" in text


async def test_an_empty_project_has_a_friendly_report() -> None:
    text = await World().report("de")
    assert "kein" in text and "Es ist nichts mehr offen" in text and "Keine gesammelt" in text


async def test_closure_is_proposed_as_a_pull_request() -> None:
    w = World(task(1, DONE, closed=3))
    assert await w.send("/closure") == "closure_proposed"
    assert "/lessons" in w.n.sent[-1].text  # nobody was asked yet
    assert [f.path for f in w.t._prs[0][1]] == [".agent-pm/closure/2026-12-07.md"]
    await w.send("/lessons")
    item = next(t for t in await w.t.list_tasks(REPO) if "type:lessons" in t.labels)
    await w.send("Test earlier", "sam", item.ref)
    await w.send("/closure")
    files = {f.path: f.content for f in w.t._prs[1][1]}
    assert set(files) == {
        ".agent-pm/closure/2026-12-07.md",
        ".agent-pm/lessons/2026-12-07.md",
    }
    assert "- Test earlier" in files[".agent-pm/lessons/2026-12-07.md"]
    assert "Lessons learned: 1" in w.n.sent[-1].text
    assert await w.t.list_files(REPO, ".agent-pm/closure") == []  # a lead merges it


async def test_strict_sources_close_on_their_own() -> None:
    c = TeamConfig.model_validate(
        {
            "project": {"leads": ["alex"]},
            "sources": {
                k: {
                    "tracker": "github",
                    "project": f"acme/{k}",
                    "isolation": "strict",
                    "allow_writes": True,
                    "leads": [lead],
                }
                for k, lead in (("eng", "sam"), ("vendor", "vic"))
            },
            "people": {
                "alex": {"channels": {"email": "a@acme.test"}},
                "sam": {"channels": {"email": "s@acme.test"}, "logins": {"eng": "sam"}},
                "vic": {"channels": {"email": "v@acme.test"}, "logins": {"vendor": "vic"}},
            },
        }
    )
    subs = {}
    for k in ("eng", "vendor"):
        r = TaskRef(tracker="github", project=f"acme/{k}", id="1")
        subs[k] = InMemoryTracker([Task(ref=r, title=f"{k} secret", status=OPEN)], signing_key=KEY)
        subs[k].name = "github"
    n = RecordingNotifier()
    multi = MultiTracker(c, subs)
    router = Router(c, Guard(c, multi, n, Signer(KEY)), n, None, today=lambda: TODAY)

    async def send(text: str) -> str:
        return await router.handle(
            InboundMessage(
                sender="x", handle="vic", ref=None, subject="", text=text, message_id=None
            )
        )

    assert await send("/lessons") == "lessons_asked"
    assert "sam" not in {m.handle for m in n.sent}
    assert await send("/closure") == "closure_proposed"
    content = subs["vendor"]._prs[0][1][0].content
    assert "vendor secret" in content and "eng secret" not in content
    assert subs["eng"]._prs == []


# ----------------------------------------------------------- adapters and CLI


async def test_github_reports_when_an_issue_was_opened_and_closed() -> None:
    issue = {
        "number": 1,
        "title": "Crash",
        "state": "closed",
        "labels": [{"name": "bug"}],
        "created_at": "2026-11-01T08:00:00Z",
        "closed_at": "2026-11-05T08:00:00Z",
        "updated_at": "2026-12-01T08:00:00Z",
        "comments": 0,
    }
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=issue))
    got = await GitHubAdapter(None, transport=transport).get_task(ref(1))
    assert quality.finished_on(got) == date(2026, 11, 5)
    assert got.created_at is not None and got.created_at.date() == date(2026, 11, 1)


def test_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["closure", "--demo"]) == 0
    assert "## Handed over" in capsys.readouterr().out
    assert main(["closure", "--demo", "--propose"]) == 2  # a lead has to ask

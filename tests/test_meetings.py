"""Decisions and meetings (#51): the decision log, agendas, notes and action items."""

import json
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from starlette.testclient import TestClient

from agentic_pm import decisions, meetings
from agentic_pm.actions import Guard
from agentic_pm.adapters import InMemoryTracker, Task, TaskStatus
from agentic_pm.adapters.base import AuditMeta, Channel, Comment, ReadOnlyAdapterError, TaskRef
from agentic_pm.adapters.multi import MultiTracker
from agentic_pm.approvals import InvalidToken, Signer
from agentic_pm.audit import render_audit_footer
from agentic_pm.chat import tags
from agentic_pm.chat.base import ChatEvent
from agentic_pm.chat.inbound import ChatRouter
from agentic_pm.cli import main
from agentic_pm.commands import asks_why, command_of, spoken
from agentic_pm.config.team import TeamConfig
from agentic_pm.decisions import Decision
from agentic_pm.email_routing import InboundMessage
from agentic_pm.inbound import Router
from agentic_pm.llm.base import ChatMessage, Completion, LLMError
from agentic_pm.notify import RecordingNotifier
from agentic_pm.records import read_block, write_block
from agentic_pm.web import create_app

KEY = "m" * 32
REPO = "acme/app"
MONDAY = date(2026, 12, 7)
TEAM = {"alex": "Alex", "sam": "Sam Lee", "kim": "Kim"}
NOTES = """Weekly, Alex and Sam.
Decision: We ship without the CSV export.
- Action: Sam: send the offer to Acme by Friday
- [ ] TODO: book a room
"""


class FakeLLM:
    name = "fake"

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.seen: list[list[ChatMessage]] = []

    async def complete(self, messages: list[ChatMessage], **_: Any) -> Completion:
        self.seen.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return Completion(text=json.dumps(reply), model="fake")


def cfg(**project: Any) -> TeamConfig:
    return TeamConfig.model_validate(
        {
            "project": {
                "tracker": "github",
                "repo": REPO,
                "leads": ["alex"],
                "allow_writes": True,
                "control_plane_url": "https://pm.example.com",
                "ticket_language": "en",
                **project,
            },
            "people": {
                "alex": {"channels": {"email": "alex@acme.test"}},
                "sam": {
                    "name": "Sam Lee",
                    "channels": {"email": "sam@acme.test", "matrix": "@sam:acme.test"},
                    "tracker_login": "samlee",
                },
                "kim": {"channels": {"email": "kim@acme.test"}, "language": "de"},
            },
        }
    )


def ref(i: int) -> TaskRef:
    return TaskRef(tracker="github", project=REPO, id=str(i))


def tracker(*tasks: Task) -> InMemoryTracker:
    base = Task(ref=ref(12), title="Invoice list", status=TaskStatus.OPEN, assignees=["samlee"])
    t = InMemoryTracker([base, *tasks], signing_key=KEY)
    t.name = "github"
    return t


class World:
    def __init__(self, *tasks: Task, llm: Any = None, **project: Any) -> None:
        self.cfg, self.t, self.n = cfg(**project), tracker(*tasks), RecordingNotifier()
        self.guard = Guard(self.cfg, self.t, self.n, Signer(KEY))
        self.router = Router(self.cfg, self.guard, self.n, llm, today=lambda: MONDAY)

    async def send(self, text: str, who: str = "alex", subject: str = "", on: int = 0) -> str:
        return await self.router.handle(
            InboundMessage(
                sender=f"{who}@acme.test",
                handle=who,
                ref=ref(on) if on else None,
                subject=subject,
                text=text,
                message_id=None,
            )
        )

    async def new(self) -> list[Task]:
        return [x for x in await self.t.list_tasks(REPO) if int(x.ref.id) > 12]

    def last(self, who: str) -> str:
        return next(m.text for m in reversed(self.n.sent) if m.handle == who)

    def token(self, who: str) -> str:
        m = re.search(r"/approve\?t=([A-Za-z0-9_.-]+)", self.last(who))
        assert m
        return m.group(1)


def decision(i: int, text: str, days_ago: int = 1, **kw: Any) -> Task:
    return Task(
        ref=ref(i),
        title=f"Decision: {text}",
        status=kw.pop("status", TaskStatus.OPEN),
        labels=["type:decision"],
        description=write_block(f"> {text}", {"decided": MONDAY - timedelta(days=days_ago), **kw}),
    )


# ----------------------------------------------------------------- commands


@pytest.mark.parametrize(
    ("subject", "text", "want"),
    [
        ("", "/decision We go with B", ("decision", "We go with B")),
        ("", "/Entscheidung: Wir nehmen B", ("decision", "Wir nehmen B")),
        ("", "/notizen\nZeile 1\nZeile 2", ("notes", "Zeile 1\nZeile 2")),
        ("", "/agenda", ("agenda", "")),
        ("", "/why no export?", ("why", "no export?")),
        ("Decision: go with B", "It is cheaper.", ("decision", "go with B\n\nIt is cheaper.")),
        ("Protokoll: Montag", "Wir haben …", ("notes", "Wir haben …")),
        ("Re: Decision: go with B", "Sounds good", None),
        ("", "The decision: is still open", None),
        ("", "/decisions are hard", None),
        ("", "Notes: login is slow again", None),
        ("Agenda: Monday", "See you there", None),
    ],
)
def test_commands_in_any_language(subject: str, text: str, want: Any) -> None:
    assert command_of(subject, text) == want


@pytest.mark.parametrize(
    ("said", "want"),
    [
        ("Plan, open day flyer by March.", "/plan open day flyer by March."),
        ("Slash plan open day", "/plan open day"),
        ("Please make a plan for the open day.", "/plan the open day."),
        ("Hey, can you draft a plan for the open day?", "/plan the open day?"),
        ("Mach bitte einen Plan für den Umzug.", "/plan den Umzug."),
        ("Kannst du einen Plan für den Umzug erstellen?", "/plan den Umzug"),
        ("Decision. We go with B.", "/decision We go with B."),
        ("Please record the decision: we go with B.", "/decision we go with B."),
        ("Entscheidung, wir nehmen B.", "/decision wir nehmen B."),
        ("Halte die Entscheidung fest: wir nehmen B.", "/decision wir nehmen B."),
        ("Meeting notes. Sam sends the offer.", "/notes Sam sends the offer."),
        ("Agenda, please.", "/agenda"),
        ("Can you prepare the agenda for Monday?", "/agenda"),
        ("Kannst du die Tagesordnung für Montag vorbereiten?", "/agenda"),
        # Ordinary updates stay ordinary updates.
        ("The plan is fine, I'll be done Friday.", None),
        ("Plan is fine for Friday.", None),
        ("Can you send the plan for #12?", None),
        ("Kannst du den Plan für #12 schicken?", None),
        ("I made a plan for the open day.", None),
        ("The decision is still open.", None),
        ("Decision is still open, I'll ask Kim.", None),
        ("The agenda is on the wiki.", None),
        ("Notes are in the folder.", None),
        ("I'm done with number twelve.", None),
    ],
)
def test_requests_said_out_loud(said: str, want: str | None) -> None:
    assert spoken(said) == want


def test_why_questions_in_plain_words() -> None:
    assert asks_why("Why did we drop the export?") and asks_why("Warum haben wir das gestrichen?")
    assert not asks_why("I know why did we") and not asks_why("Why did we " + "x " * 200)


# ---------------------------------------------------------------- decisions


async def test_decision_becomes_a_record_linked_from_its_task() -> None:
    w = World()
    assert await w.send("/decision Ship <b>without</b> export", on=12) == "decision_recorded"
    (d,) = await w.new()
    assert d.labels == ["type:decision"] and d.title.startswith("Decision: Ship")
    assert "<b>" not in (d.description or "") and "what Alex sent" in (d.description or "")
    block = read_block(d.description)
    assert block["about"] == "#12" and str(block["decided"]) == "2026-12-07"
    task = await w.t.get_task(ref(12))
    assert "Decision recorded: #13" in task.comments[-1].body
    assert "#13" in w.last("alex")


async def test_decision_said_in_a_thread_is_captured() -> None:
    llm = FakeLLM(
        {"kind": "decision", "problem": "", "root_cause": "", "fix": "", "verification": ""}
    )
    w = World(llm=llm)
    assert await w.send("We agreed to go with provider B.", "sam", on=12) == "decision_recorded"
    (d,) = await w.new()
    assert "> We agreed to go with provider B." in (d.description or "")


async def test_decision_files_go_through_a_pull_request() -> None:
    w = World(decision_log="repo")
    await w.send("/decision Wir nehmen Größe L")
    assert await w.new() == []
    log = await decisions.load(w.cfg, w.t, "alex")
    assert log == []  # only merged files count
    w.t.merge_pull_request(1)
    (d,) = await decisions.load(w.cfg, w.t, "alex")
    assert d.where == ".agent-pm/decisions/0001-wir-nehmen-grosse-l.md"
    assert d.title == "Wir nehmen Größe L" and d.decided == MONDAY
    assert "agent-pm" not in d.text
    await w.send("/decision Second one")
    assert w.t._prs[-1][1][0].path.endswith("/0002-second-one.md")


async def test_decision_that_cant_be_saved_says_so() -> None:
    w = World()
    w.t.capabilities = w.t.capabilities.model_copy(update={"writes": False})
    assert await w.send("/decision X is Y") == "writes_disabled"
    assert "haven't saved" in w.last("alex")


def test_search_ranks_and_never_guesses() -> None:
    log = [
        Decision(title="Decision: Drop the CSV export", text="Finance is fine", where="#1"),
        Decision(title="Decision: Use Postgres", text="One export job needs it", where="#2"),
        Decision(title="Decision: Rename app", text="Shorter", where="#3", about="#12"),
    ]
    assert [d.where for d in decisions.search("why did we drop the exports?", log)] == ["#1"]
    assert [d.where for d in decisions.search("what about #12", log)] == ["#3"]
    assert decisions.search("why did we decide that", log) == []
    assert decisions.search("holiday policy", log) == []


async def test_why_answers_with_the_recorded_words() -> None:
    old = decision(20, "Drop the CSV export", status=TaskStatus.CLOSED)
    w = World(decision(21, "Drop the CSV export for now"), old)
    assert await w.send("/why did we drop the export") == "why_answered"
    text = w.last("alex")
    assert text.index("#21") < text.index("#20") and "no longer applies" in text
    assert "> Drop the CSV export for now" in text and "```" not in text
    # In plain words it's answered too, but only when there is something to say.
    assert await w.send("Why did we drop the export?", on=12) == "why_answered"
    assert await w.send("Why did we paint it blue?", on=12) == "note"
    await w.send("/why is it blue")
    assert "don't want to guess" in w.last("alex")


# ------------------------------------------------------------------- agenda


async def test_agenda_lists_what_needs_the_meeting() -> None:
    footer = render_audit_footer(AuditMeta(actor="alex", channel=Channel.WEB, reason="x"), KEY)

    def no(body: str) -> list[Comment]:
        return [Comment(author="agent-pm", body=body, created_at=datetime.now(UTC))]

    def rec(i: int, kind: str, title: str, **kw: Any) -> Task:
        return Task(ref=ref(i), title=title, status=TaskStatus.OPEN, labels=[f"type:{kind}"], **kw)

    w = World(
        rec(20, "change-request", "Add export"),
        rec(21, "change-request", "Add fax", comments=no(f"🙅 no\n\n{footer}")),
        rec(22, "plan-draft", "Plan <i>B</i>", comments=no("🙅 pasted by someone")),
        rec(
            23,
            "risk",
            "Supplier late",
            description=write_block("", {"probability": 4, "impact": 4}),
        ),
        rec(24, "risk", "Tiny", description=write_block("", {"probability": 1, "impact": 1})),
        decision(25, "Use Postgres"),
        decision(26, "Ancient history", days_ago=90),
    )
    assert await w.send("/agenda") == "agenda_sent"
    text = w.last("alex")
    assert "change request #20 Add export" in text and "#21" not in text
    assert "plan draft #22 Plan &lt;i&gt;B" in text
    assert "Who owns #23 Supplier late?" in text and "score 16" in text
    assert "#24" not in text and "#25" in text and "#26" not in text


async def test_empty_agenda_says_the_meeting_may_not_be_needed() -> None:
    w = World()
    await w.send("/agenda", "kim")
    assert "Agenda-Entwurf" in w.last("kim") and "gar nicht" in w.last("kim")


# -------------------------------------------------------------------- notes


def test_marked_lines_work_without_a_model() -> None:
    out = meetings.marked_lines(NOTES + "**Aufgabe:** @kim: Raum buchen bis morgen", TEAM, MONDAY)
    assert [d.text for d in out.decisions] == ["We ship without the CSV export."]
    got = [(a.title, a.owner, a.due) for a in out.actions]
    assert got == [
        ("send the offer to Acme", "sam", date(2026, 12, 11)),
        ("book a room", None, None),
        ("Raum buchen", "kim", date(2026, 12, 8)),
    ]


def answer(title: str = "Send the offer", owner: Any = "sam", due: Any = None) -> dict[str, Any]:
    return {"decisions": [], "actions": [{"title": title, "owner": owner, "due_words": due}]}


async def read(llm: Any, text: str = "Sam will send the offer by Friday.") -> Any:
    return await meetings.read_notes(
        llm, text, team=TEAM, sender="alex", ticket_language="en", today=MONDAY
    )


async def test_model_answer_is_grounded_in_the_notes() -> None:
    notes, problems = await read(FakeLLM(answer(due="by Friday")))
    assert problems == [] and notes.actions[0].due == date(2026, 12, 11)
    # A date or a person the notes don't mention is dropped, not believed.
    notes, _ = await read(FakeLLM(answer(owner="kim", due="tomorrow")))
    assert notes.actions[0].owner is None and notes.actions[0].due is None
    notes, _ = await read(FakeLLM(answer(owner="alex")), "I'll send the offer.")
    assert notes.actions[0].owner == "alex"  # "I" is whoever sent the notes


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        (answer("Send 3 offers"), "numbers"),
        (answer("Close #99"), "invented ticket ids"),
        (answer(owner="eve"), "unknown owners"),
        (answer("x" * 400), "longer than"),
        (answer(" "), "empty entry"),
    ],
)
async def test_invented_answers_get_one_more_try_then_marked_lines(bad: Any, why: str) -> None:
    llm = FakeLLM(bad, answer())
    notes, problems = await read(llm)
    assert problems == [] and notes.actions[0].title == "Send the offer"
    assert why in llm.seen[1][0].content
    notes, problems = await read(FakeLLM(bad, bad), NOTES)
    assert why in " ".join(problems) and len(notes.actions) == 2


async def test_model_down_falls_back() -> None:
    notes, problems = await read(FakeLLM(LLMError("down")), NOTES)
    assert problems and len(notes.decisions) == 1


async def test_notes_are_filed_and_reported() -> None:
    w = World()
    assert await w.send(NOTES, subject="Meeting notes: weekly") == "notes_filed"
    new = await w.new()
    assert [x.labels for x in new] == [["type:decision"]]  # no task before Sam says yes
    report = w.last("alex")
    assert "#13 We ship without" in report and "Sam Lee: send the offer" in report
    assert "Who takes these?" in report and "book a room" in report
    assert "send the offer to Acme" in w.last("sam") and "11 Dec 2026" in w.last("sam")


async def test_notes_without_content_or_too_long_file_nothing() -> None:
    w = World()
    assert await w.send("/notes We talked. It was nice.") == "notes_empty"
    assert await w.send("/notes " + "x" * 13_000) == "notes_too_long"
    assert await w.send("/notes") == "command_empty"
    assert await w.new() == []


# ------------------------------------------------------------- action items


async def test_owner_confirms_and_gets_the_task_once() -> None:
    w = World()
    await w.send("/notes Action: Sam: send the offer by Friday", on=12)
    client = TestClient(create_app(w.guard))
    page = client.get("/approve", params={"t": w.token("sam")})
    assert page.status_code == 200 and "send the offer" in page.text
    assert await w.new() == []  # looking changes nothing
    yes = {"t": w.token("sam"), "decision": "approve"}
    assert "I've created the task" in client.post("/approve", data=yes).text
    (task,) = await w.new()
    assert task.assignees == ["samlee"] and task.due == date(2026, 12, 11) and not task.labels
    assert "#12" in (task.description or "")
    assert "already" in client.post("/approve", data=yes).text
    no = {**yes, "decision": "decline"}
    assert "already" in client.post("/approve", data=no).text
    assert len(await w.new()) == 1


async def test_owner_declines_and_the_sender_hears_about_it() -> None:
    w = World()
    await w.send("/notes Action: Sam: send the offer")
    out = await w.guard.decide_action(w.token("sam"), approve=False)
    assert out.status == "action_declined" and await w.new() == []
    assert "Sam Lee didn't take on" in w.last("alex")


async def test_action_link_is_bound_to_its_owner_and_kind() -> None:
    w = World()
    await w.send("/notes Action: Sam: send the offer")
    token = w.token("sam")
    with pytest.raises(InvalidToken):
        await w.guard.decide_action(token[:-3] + "abc", approve=True)
    with pytest.raises(InvalidToken):
        await w.guard.decide(token, approve=True)
    with pytest.raises(InvalidToken):
        await w.guard.decide_plan(token, approve=True)
    del w.cfg.people["sam"]
    assert (await w.guard.decide_action(token, approve=True)).status == "stale"
    assert await w.new() == []


async def test_action_needs_writes() -> None:
    w = World()
    meta = AuditMeta(actor="alex", channel=Channel.EMAIL, reason="x")
    w.t.capabilities = w.t.capabilities.model_copy(update={"writes": False})
    with pytest.raises(ReadOnlyAdapterError):
        await w.guard.propose_action("X", "sam", meta, due=None, about=None)


async def test_html_in_an_action_item_stays_text() -> None:
    w = World()
    await w.send("/notes Action: Sam: try <script>alert(1)</script>")
    page = TestClient(create_app(w.guard)).get("/approve", params={"t": w.token("sam")})
    assert "<script>" not in page.text and "&lt;script&gt;" in page.text


# --------------------------------------------------------- sources and chat


async def test_strict_sources_stay_apart() -> None:
    c = TeamConfig.model_validate(
        {
            "project": {"leads": ["alex"], "control_plane_url": "https://pm.example.com"},
            "sources": {
                k: {
                    "tracker": "github",
                    "project": f"acme/{k}",
                    "isolation": "strict",
                    "allow_writes": True,
                }
                for k in ("eng", "vendor")
            },
            "people": {
                "alex": {"channels": {"email": "alex@acme.test"}},
                "sam": {"channels": {"email": "sam@acme.test"}, "logins": {"eng": "sam"}},
                "vic": {"channels": {"email": "vic@acme.test"}, "logins": {"vendor": "vic"}},
            },
        }
    )
    subs = {}
    for k in ("eng", "vendor"):
        subs[k] = InMemoryTracker(signing_key=KEY)
        subs[k].name = "github"
    n = RecordingNotifier()
    multi = MultiTracker(c, subs)
    router = Router(c, Guard(c, multi, n, Signer(KEY)), n, None, today=lambda: MONDAY)

    async def send(who: str, text: str) -> str:
        return await router.handle(
            InboundMessage(sender="x", handle=who, ref=None, subject="", text=text, message_id=None)
        )

    assert await send("alex", "/decision Which one?") == "which_source"  # belongs to both
    assert await send("vic", "/decision Raise the price") == "decision_recorded"
    assert len(await subs["vendor"].list_tasks("acme/vendor")) == 1
    await send("sam", "/why raise the price")
    assert "Raise the price" not in n.sent[-1].text
    await send("sam", "/agenda")
    assert "price" not in n.sent[-1].text
    # Naming someone from the other side doesn't reach them.
    await send("sam", "/notes Action: Vic: send the offer")
    assert not [m for m in n.sent if m.handle == "vic" and "approve?t=" in m.text]


class Transport:
    name = "matrix"

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, evt: ChatEvent, text: str) -> None:
        self.replies.append(text)


async def test_a_command_in_chat_is_never_read_as_an_answer() -> None:
    w = World()
    chat = ChatRouter(w.cfg, w.router, today=lambda: MONDAY)
    evt = ChatEvent(
        platform="matrix",
        sender="@sam:acme.test",
        room="!r",
        event_id="1",
        text="/decision #12 ships Friday",
        reply_to_text=tags.Tag(id="12", ask="due").render(),
    )
    transport: Any = Transport()
    assert await chat.handle(transport, evt) == "decision_recorded"
    assert transport.replies == []


@pytest.mark.parametrize("voice", [True, False])
async def test_only_voice_notes_are_read_as_spoken_requests(voice: bool) -> None:
    class Ear:
        async def transcribe(self, audio: bytes, language: str | None = None) -> str:
            return "Decision, we go with provider B."

    class VoiceTransport(Transport):
        async def fetch_audio(self, evt: ChatEvent, audio_id: str) -> bytes:
            return b"OGG"

    w = World()
    chat = ChatRouter(w.cfg, w.router, Ear(), today=lambda: MONDAY)
    evt = ChatEvent(
        platform="matrix",
        sender="@sam:acme.test",
        room="!r",
        event_id="1",
        text="" if voice else "Decision, we go with provider B.",
        audio=["a"] if voice else [],
    )
    transport: Any = VoiceTransport()
    got = await chat.handle(transport, evt)
    assert got == ("decision_recorded" if voice else "asked_for_task")
    assert len(await w.new()) == int(voice)


def test_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["agenda", "--demo"]) == 0
    assert "Agenda" in capsys.readouterr().out
    assert main(["why", "--demo", "the", "export"]) == 1
    assert main(["agenda", "--demo", "--person", "nobody"]) == 2

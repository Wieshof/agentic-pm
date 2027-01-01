"""Closing a project (#55): lessons learned, and a report of delivered against planned.

Both are started by a lead and need no database:

1. `/lessons`: the agent creates one `type:lessons` item and asks everyone in the
   project one short question, in their own channel. The question is about that item,
   so a plain reply lands there as a comment. Who hasn't answered is never listed.
2. `/closure`: the report is computed live from the tracker, the baselines and the
   answers, and proposed as a pull request with two Markdown files:
   `.agent-pm/closure/YYYY-MM-DD.md` and `.agent-pm/lessons/YYYY-MM-DD.md` (without
   names). Like a baseline, it counts once a lead merges it.
"""

from __future__ import annotations

import hashlib
from datetime import date
from typing import TYPE_CHECKING

from pydantic import BaseModel

from agentic_pm import baselines, i18n, quality, raid, records
from agentic_pm.adapters.base import (
    CLOSED_STATUSES,
    AuditMeta,
    NewTask,
    PullRequest,
    ReadOnlyAdapterError,
    RecordType,
    RepoFile,
    RepoWriter,
    Task,
    TaskStatus,
    TrackerAdapter,
)
from agentic_pm.audit import audit_meta_in
from agentic_pm.baselines import Baseline
from agentic_pm.changes import declined
from agentic_pm.knowledge import inert

if TYPE_CHECKING:
    from agentic_pm.actions import Guard
    from agentic_pm.config.team import TeamConfig

CLOSURE_DIR = ".agent-pm/closure"
LESSONS_DIR = ".agent-pm/lessons"
LESSON = "lesson learned"  # audit reason that marks an answer
MAX_LISTED = 100
MAX_LESSON = 2000


def _one_line(text: str) -> str:
    return " ".join(inert(text).split())


def _label(t: Task) -> str:
    return f"{t.ref.label} {_one_line(t.title)}"


# ----------------------------------------------------------- lessons learned


async def lessons_item(
    cfg: TeamConfig, adapter: TrackerAdapter, source: str | None, *, closed: bool = False
) -> Task | None:
    """The newest `type:lessons` item of this source, with its comments. Only an open one,
    unless `closed`: the report also reads a round the lead has already closed."""
    found = [
        t
        for t in await adapter.list_tasks(
            baselines.project_of(cfg, source) or cfg.scope, include_closed=closed
        )
        if t.ref.source == source
        and (closed or t.status not in CLOSED_STATUSES)
        and records.record_type(t, cfg) is RecordType.LESSONS
    ]
    if not found:
        return None
    newest = max(found, key=lambda t: (len(t.ref.id), t.ref.id))
    return await adapter.get_task(newest.ref)


async def ask_lessons(guard: Guard, source: str | None, meta: AuditMeta) -> tuple[Task, int]:
    """Create the item and ask everyone in the source once. Returns (item, people asked);
    0 if this round was already started."""
    cfg = guard.cfg
    if not records.can_create(guard.adapter):
        raise ReadOnlyAdapterError("this tracker can't take new items")
    if (existing := await lessons_item(cfg, guard.adapter, source)) is not None:
        return existing, 0
    t = i18n.texts("closure", cfg.ticket_language_of(source))
    item = await guard.create(
        baselines.project_of(cfg, source),
        NewTask(title=t["lessons_title"], description=t["lessons_about"], type=RecordType.LESSONS),
        meta,
    )
    asked = 0
    for handle in cfg.people:
        if not cfg.belongs(handle, source):
            continue
        p = i18n.texts("closure", cfg.language_of(handle))
        asked += await guard.notifier.notify(
            handle,
            p["ask_subject"],
            p["ask_body"].format(name=cfg.display_name(handle), task=item.ref.label),
            ref=item.ref,
        )
    return item, asked


async def keep_lesson(guard: Guard, item: Task, text: str, meta: AuditMeta) -> None:
    """One answer, as an audited comment on the item."""
    quoted = "\n".join(f"> {x}" if x else ">" for x in inert(text.strip())[:MAX_LESSON].split("\n"))
    await guard.comment(item.ref, quoted, meta.model_copy(update={"reason": LESSON}))


def lessons_in(item: Task | None, signing_key: str | bytes | None) -> list[str]:
    """The answers on the item. Only the agent's own signed comments count."""
    out = []
    for c in item.comments if item is not None else []:
        meta = audit_meta_in(c.body, signing_key)
        if meta is None or meta.reason != LESSON:
            continue
        lines = [x[1:].removeprefix(" ") for x in c.body.splitlines() if x.startswith(">")]
        if text := "\n".join(lines).strip():
            out.append(text)
    return out


# ------------------------------------------------------------------- report


class Milestone(BaseModel):
    name: str
    planned: date | None = None  # first baseline
    agreed: date | None = None  # latest baseline
    finished: date | None = None  # None while work is open
    open: int = 0


class Closure(BaseModel):
    today: date
    first: Baseline | None = None
    latest: Baseline | None = None
    milestones: list[Milestone] = []
    done: list[Task] = []
    open: list[Task] = []
    cancelled: list[Task] = []
    planned_done: int = 0  # items of the first baseline …
    planned_open: int = 0
    planned_dropped: int = 0  # … cancelled, or gone from the tracker
    added: int = 0  # finished or open work that wasn't in it
    accepted: list[quality.Milestone] = []  # acceptance and tests
    defects: quality.Defects = quality.Defects()
    changes: dict[str, int] = {}  # approved | declined | waiting
    waiting_changes: list[Task] = []
    risks: list[raid.RaidItem] = []  # still open
    decisions: list[Task] = []
    lessons: list[str] = []


async def gather(
    cfg: TeamConfig,
    adapter: TrackerAdapter,
    source: str | None,
    today: date,
    *,
    signing_key: str | bytes | None = None,
) -> Closure:
    project = baselines.project_of(cfg, source)
    tasks = [
        t
        for t in await adapter.list_tasks(project or cfg.scope, include_closed=True)
        if t.ref.source == source
    ]
    work = [t for t in tasks if records.record_type(t, cfg) is None]
    first = await baselines.first(adapter, project) if project else None
    latest = await baselines.latest(adapter, project) if project else None
    out = Closure(
        today=today,
        first=first,
        latest=latest,
        done=[t for t in work if t.status is TaskStatus.DONE],
        open=[t for t in work if t.status not in CLOSED_STATUSES],
        cancelled=[t for t in work if t.status is TaskStatus.CLOSED],
        accepted=[m for m in quality.by_milestone(quality.work_of(tasks, cfg)) if m.has_data],
        defects=quality.defects(quality.work_of(tasks, cfg), today),
        risks=[i for t in tasks if (i := raid.parse(t, cfg)) is not None and i.open],
        lessons=lessons_in(await lessons_item(cfg, adapter, source, closed=True), signing_key),
    )
    out.risks.sort(key=lambda i: (-(i.score or 0), i.task.ref.label))

    if first is not None:
        status = {t.ref.id: t.status for t in work}
        ids = {i.id for i in first.items}
        out.planned_done = sum(status.get(i) is TaskStatus.DONE for i in ids)
        out.planned_open = sum(i in status and status[i] not in CLOSED_STATUSES for i in ids)
        out.planned_dropped = len(ids) - out.planned_done - out.planned_open
        out.added = sum(t.ref.id not in ids for t in [*out.done, *out.open])

    names: dict[str, None] = {}
    for b in (first, latest):
        names |= dict.fromkeys(b.milestones if b else {})
    names |= dict.fromkeys(t.milestone for t in [*out.done, *out.open] if t.milestone)
    for name in names:
        left = [t for t in out.open if t.milestone == name]
        ends = [d for t in out.done if t.milestone == name and (d := quality.finished_on(t))]
        out.milestones.append(
            Milestone(
                name=name,
                planned=first.milestones.get(name) if first else None,
                agreed=latest.milestones.get(name) if latest else None,
                finished=max(ends) if ends and not left else None,
                open=len(left),
            )
        )
    out.milestones.sort(key=lambda m: (m.agreed or m.planned or date.max, m.name.casefold()))

    counts = {"approved": 0, "declined": 0, "waiting": 0}
    for t in tasks:
        kind = records.record_type(t, cfg)
        if kind is RecordType.DECISION and t.status not in CLOSED_STATUSES:
            out.decisions.append(t)
        if kind is not RecordType.CHANGE_REQUEST:
            continue
        if t.status is TaskStatus.DONE:
            counts["approved"] += 1
        elif t.status is TaskStatus.CLOSED or declined(await adapter.get_task(t.ref), signing_key):
            counts["declined"] += 1
        else:
            counts["waiting"] += 1
            out.waiting_changes.append(t)
    out.changes = counts
    return out


def _listed(entries: list[str], lang: str) -> list[str]:
    lines = [f"- {e}" for e in entries[:MAX_LISTED]]
    if len(entries) > MAX_LISTED:
        more = i18n.texts("closure", lang)["more"]
        lines.append(f"- {more.format(n=len(entries) - MAX_LISTED)}")
    return lines


def _milestone_line(m: Milestone, lang: str) -> str:
    t = i18n.texts("closure", lang)
    bits = []
    if m.planned:
        bits.append(t["ms_planned"].format(date=m.planned.isoformat()))
    if m.agreed and m.agreed != m.planned:
        bits.append(t["ms_agreed"].format(date=m.agreed.isoformat()))
    target = m.agreed or m.planned
    if m.finished is None:
        bits.append(t["ms_open"].format(n=m.open) if m.open else t["ms_unknown"])
    else:
        text = t["ms_finished"].format(date=m.finished.isoformat())
        if target is not None:
            late = (m.finished - target).days
            days = i18n.plural(lang, "days", late)
            text += " " + (t["ms_late"].format(days=days) if late > 0 else t["ms_on_time"])
        bits.append(text)
    return f"**{_one_line(m.name)}:** " + ", ".join(bits)


def _delivery_lines(c: Closure, lang: str) -> list[str]:
    t = i18n.texts("closure", lang)
    lines = [t["totals"].format(done=len(c.done), open=len(c.open), cancelled=len(c.cancelled))]
    if c.first is None:
        return [*lines, t["no_baseline"]]
    return [
        *lines,
        t["planned"].format(
            date=c.first.taken.isoformat(),
            n=len({i.id for i in c.first.items}),
            done=c.planned_done,
            open=c.planned_open,
            dropped=c.planned_dropped,
        ),
        t["added"].format(n=c.added),
    ]


def render(c: Closure, lang: str) -> str:
    """The report as Markdown. Names no one: who owns what is in the tracker."""
    t = i18n.texts("closure", lang)
    lines = [f"# {t['title'].format(date=c.today.isoformat())}", "", t["intro"]]

    def section(heading: str, body: list[str]) -> None:
        if body:
            lines.extend(["", f"## {heading}", "", *body])

    section(t["h_delivered"], [f"- {x}" for x in _delivery_lines(c, lang)])
    section(t["h_milestones"], [f"- {_milestone_line(m, lang)}" for m in c.milestones])
    section(
        t["h_changes"],
        [f"- {t['changes'].format(n=sum(c.changes.values()), **c.changes)}"]
        if sum(c.changes.values())
        else [],
    )
    checks = [f"- {quality.milestone_line(m, lang)}" for m in c.accepted]
    for m in c.accepted:
        checks += [f"- {t['unaccepted'].format(task=_label(x))}" for x in m.unaccepted]
    if c.defects.total:
        fixed = c.defects.total - c.defects.open
        checks.append(f"- {t['defects'].format(total=c.defects.total, fixed=fixed)}")
    section(t["h_quality"], checks)

    handover = [
        _label(x) + ("" if x.assignees else f" · {t['nobody']}")
        for x in sorted(c.open, key=lambda x: (x.due or date.max, x.ref.label))
    ]
    risks = [_risk(i, lang) for i in c.risks]
    lines += ["", f"## {t['h_handover']}", ""]
    if not (handover or risks or c.waiting_changes):
        lines.append(t["nothing_open"])
    for heading, entries in (
        (t["open_work"], handover),
        (t["open_risks"], risks),
        (t["open_changes"], [_label(x) for x in c.waiting_changes]),
    ):
        if entries:
            lines += [f"**{heading}**", "", *_listed(entries, lang), ""]
    section(t["h_decisions"], _listed([_label(d) for d in c.decisions], lang))
    section(t["h_lessons"], _lesson_lines(c.lessons) or [t["no_lessons"]])
    return "\n".join(lines).replace("\n\n\n", "\n\n").rstrip() + "\n"


def _risk(i: raid.RaidItem, lang: str) -> str:
    score = i18n.texts("raid", lang)["score"].format(score=i.score) if i.score is not None else ""
    return " · ".join(x for x in (_label(i.task), score) if x)


def _lesson_lines(lessons: list[str]) -> list[str]:
    return ["- " + text.replace("\n", "\n  ") for text in lessons]


def summary(c: Closure, lang: str) -> str:
    """The short version for the lead's channel."""
    t = i18n.texts("closure", lang)
    left = len(c.open) + len(c.risks) + len(c.waiting_changes)
    return "\n".join(
        f"  • {x}"
        for x in (
            *_delivery_lines(c, lang),
            t["left"].format(n=left),
            t["n_lessons"].format(n=len(c.lessons)),
        )
    )


async def propose(
    cfg: TeamConfig, adapter: TrackerAdapter, c: Closure, source: str | None, meta: AuditMeta
) -> PullRequest | None:
    """A pull request with the report (and the lessons); None without a repository."""
    project = baselines.project_of(cfg, source)
    if not isinstance(adapter, RepoWriter) or not adapter.capabilities.writes or not project:
        return None
    lang = cfg.ticket_language_of(source)
    t = i18n.texts("closure", lang)
    day = c.today.isoformat()
    files = [RepoFile(path=f"{CLOSURE_DIR}/{day}.md", content=render(c, lang))]
    if c.lessons:
        text = "\n".join([f"# {t['lessons_file'].format(date=day)}", "", *_lesson_lines(c.lessons)])
        files.append(RepoFile(path=f"{LESSONS_DIR}/{day}.md", content=text + "\n"))
    digest = hashlib.sha256("\0".join(f.content for f in files).encode()).hexdigest()[:8]
    try:
        return await adapter.open_pull_request(
            project,
            branch=f"agent-pm/closure-{day}-{digest}",
            title=t["title"].format(date=day),
            body=t["pr_body"],
            files=files,
            meta=meta,
        )
    except ReadOnlyAdapterError:
        return None  # this source has no repository the agent can write to

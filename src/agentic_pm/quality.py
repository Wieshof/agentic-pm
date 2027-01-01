"""Quality (#55): is the work accepted, tested, and getting better or worse?

Everything is read from ordinary tracker items, nothing is stored:

* **Acceptance criteria** are the checkboxes under an "Acceptance criteria" heading in
  a task's text (plans the agent drafts have them). Ticked means met.
* **Tests and UAT** are items with a label like `test` or `uat`. Done means passed.
* **Defects** are items with a label like `bug`. Their trend is the number of open ones
  at the end of each of the last weeks, from when they were opened and finished.

The labels and headings are in the language files. Numbers are per milestone, never
per person (ADR-0004).
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from pydantic import BaseModel

from agentic_pm import i18n, records
from agentic_pm.adapters.base import CLOSED_STATUSES, Task, TaskStatus
from agentic_pm.config.team import TeamConfig
from agentic_pm.knowledge import inert

TREND_WEEKS = 4
_BOX = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+\S")


class Milestone(BaseModel):
    """Acceptance and test status of one milestone (`name` None: work without one)."""

    name: str | None
    met: int = 0  # acceptance criteria ticked …
    criteria: int = 0  # … of these
    tests_done: int = 0
    tests: int = 0
    uat_done: int = 0
    uat: int = 0
    defects: int = 0  # open ones
    unaccepted: list[Task] = []  # finished, but with criteria nobody ticked
    open_work: int = 0
    due: date | None = None  # latest date of its work

    @property
    def has_data(self) -> bool:
        return bool(self.criteria or self.tests or self.uat or self.defects)

    @property
    def settled(self) -> bool:
        """Nothing left to do or to check."""
        return not (
            self.open_work
            or self.unaccepted
            or self.defects
            or self.tests > self.tests_done
            or self.uat > self.uat_done
        )


class Defects(BaseModel):
    open: int = 0
    total: int = 0
    urgent: int = 0  # open ones with a label like `critical`
    opened: int = 0  # in the last TREND_WEEKS weeks
    fixed: int = 0
    points: list[int] = []  # open at each week's end, oldest first; [] if dates are unknown

    @property
    def growth(self) -> int:
        return self.points[-1] - self.points[0] if self.points else 0


def _has_label(task: Task, key: str) -> bool:
    return bool({x.casefold() for x in task.labels} & set(i18n.words(key)))


def is_defect(task: Task) -> bool:
    return _has_label(task, "defect_labels")


def finished_on(task: Task) -> date | None:
    """When it was finished: the tracker's own date, else its last change."""
    if task.status not in CLOSED_STATUSES:
        return None
    when = task.closed_at or task.updated_at
    return when.date() if when else None


@i18n.cached
def _heading() -> re.Pattern[str]:
    words = i18n.alternation("acceptance_headings")
    return re.compile(rf"^\s*(?:#+\s*)?[*_]*(?:{words})[*_]*\s*:?\s*[*_]*\s*$", re.I)


def criteria(text: str | None) -> tuple[int, int]:
    """(ticked, all) checkboxes under an acceptance criteria heading."""
    met = total = 0
    inside = False
    for line in (text or "").splitlines():
        if _heading().match(line):
            inside = True
        elif inside and (m := _BOX.match(line)):
            total += 1
            met += m[1] != " "
        elif inside and line.strip() and not line.startswith((" ", "\t")):
            inside = False  # the next paragraph or heading
    return met, total


def work_of(tasks: list[Task], cfg: TeamConfig) -> list[Task]:
    """Without records (risks, decisions, …) and without what was cancelled."""
    return [
        t
        for t in tasks
        if t.status is not TaskStatus.CLOSED and records.record_type(t, cfg) is None
    ]


def by_milestone(work: list[Task]) -> list[Milestone]:
    """Status per milestone, earliest first; work without a milestone comes last."""
    found: dict[tuple[str | None, str | None], Milestone] = {}
    for t in work:
        m = found.setdefault((t.ref.source, t.milestone), Milestone(name=t.milestone))
        done = t.status is TaskStatus.DONE
        if t.due is not None:
            m.due = max(m.due, t.due) if m.due else t.due
        if is_defect(t):
            m.defects += not done
            continue
        m.open_work += not done
        if _has_label(t, "uat_labels"):
            m.uat += 1
            m.uat_done += done
        elif _has_label(t, "test_labels"):
            m.tests += 1
            m.tests_done += done
        met, total = criteria(t.description)
        m.met += met
        m.criteria += total
        if done and met < total:
            m.unaccepted.append(t)
    return sorted(
        found.values(), key=lambda m: (m.name is None, m.due or date.max, (m.name or "").casefold())
    )


def defects(work: list[Task], today: date, weeks: int = TREND_WEEKS) -> Defects:
    bugs = [t for t in work if is_defect(t)]
    still = [t for t in bugs if t.status is not TaskStatus.DONE]
    out = Defects(
        open=len(still),
        total=len(bugs),
        urgent=sum(_has_label(t, "urgent_labels") for t in still),
    )
    if not bugs or any(t.created_at is None for t in bugs):
        return out  # without the dates a trend would be a guess
    spans = [(t.created_at.date(), finished_on(t)) for t in bugs if t.created_at is not None]
    since = today - timedelta(weeks=weeks)
    out.opened = sum(opened > since for opened, _ in spans)
    out.fixed = sum(end is not None and end > since for _, end in spans)
    out.points = [
        sum(opened <= day and (end is None or end > day) for opened, end in spans)
        for day in (today - timedelta(weeks=w) for w in range(weeks, -1, -1))
    ]
    return out


# ------------------------------------------------------------------- texts


def _one_line(text: str) -> str:
    return " ".join(inert(text).split())


def milestone_line(m: Milestone, lang: str) -> str:
    t = i18n.texts("quality", lang)
    bits = []
    if m.criteria:
        bits.append(t["criteria"].format(met=m.met, total=m.criteria))
    if m.tests:
        bits.append(t["tests"].format(done=m.tests_done, total=m.tests))
    if m.uat:
        bits.append(t["uat"].format(done=m.uat_done, total=m.uat))
    if m.defects:
        bits.append(i18n.plural(lang, "open_defects", m.defects))
    return f"{_one_line(m.name) if m.name else t['no_milestone']}: " + " · ".join(bits)


def defect_line(d: Defects, lang: str) -> str:
    t = i18n.texts("quality", lang)
    if not d.points:
        return i18n.plural(lang, "open_defects", d.open)
    arrow = " ↑" if d.growth > 0 else " ↓" if d.growth < 0 else ""
    return t["trend"].format(
        points=" → ".join(map(str, d.points)) + arrow, opened=d.opened, fixed=d.fixed
    )


def sections(tasks: list[Task], cfg: TeamConfig, today: date, lang: str) -> list[str]:
    """Lines for the weekly digest: milestones with something left to check, then defects."""
    work = work_of(tasks, cfg)
    t = i18n.texts("quality", lang)
    lines = []
    for m in by_milestone(work):
        if not m.has_data or m.settled:
            continue
        lines.append(milestone_line(m, lang))
        if m.unaccepted:
            names = ", ".join(x.ref.label for x in m.unaccepted[:5])
            more = len(m.unaccepted) - 5
            lines.append(t["unaccepted"].format(tasks=names + (f" (+{more})" if more > 0 else "")))
    d = defects(work, today)
    if d.open or d.opened or d.fixed:
        lines.append(f"{t['defects']}: {defect_line(d, lang)}")
    return lines

"""Monthly health check (#54): how the project is doing, at team and project level only.

Computed live from the tracker and the repository, for the last 30 days:

* **Schedule:** on-time rate of the work finished in the window, and slippage per
  milestone against the latest merged baseline (#52).
* **Scope:** change requests raised, approved, declined and waiting, and how many
  days the approved ones moved dates (#50).
* **Risks:** open RAID items, the high ones, their age, overdue reviews, unowned (#49).
* **Knowledge:** how many of the finished tasks got a how-to (#10).

Each area gets a RAG status with its reasons (deterministic rules, below), and the
report ends with the decisions needed. No person is named or counted anywhere
(ADR-0004): every number is about the work.
"""

from __future__ import annotations

import contextlib
from datetime import date, timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from agentic_pm import i18n, records
from agentic_pm.adapters.base import (
    CLOSED_STATUSES,
    RecordType,
    Task,
    TaskNotFoundError,
    TaskStatus,
    TrackerAdapter,
)
from agentic_pm.baselines import Baseline, Slip, slippage
from agentic_pm.changes import declined as was_declined
from agentic_pm.knowledge import HOWTO_MARKERS
from agentic_pm.raid import HIGH_SCORE, RaidItem

if TYPE_CHECKING:
    from agentic_pm.config.team import TeamConfig
    from agentic_pm.engine.dependencies import DependencyGraph

WINDOW_DAYS = 30
MAX_FETCH = 200  # finished tasks read one by one for their how-tos, per run

Rag = Literal["green", "amber", "red", "grey"]
RAG_ICON = {"green": "🟢", "amber": "🟠", "red": "🔴", "grey": "⚪"}


class Area(BaseModel):
    key: str  # schedule | scope | risks | knowledge
    rag: Rag
    facts: list[str] = []  # numbers, in the reader's language
    reasons: list[str] = []  # why it isn't green


class Report(BaseModel):
    since: date
    today: date
    areas: list[Area]
    decisions: list[str] = []

    @property
    def overall(self) -> Rag:
        rags = [a.rag for a in self.areas if a.rag != "grey"]
        for level in ("red", "amber", "green"):
            if level in rags:
                return level
        return "grey"


# ------------------------------------------------------------------- inputs


class Inputs(BaseModel):
    """Everything the report is computed from, already limited to what a lead may see."""

    finished: list[Task] = []  # done in the window
    howtos: int = 0  # of `finished`, how many got a how-to
    slips: list[Slip] = []
    baseline: date | None = None
    changes: list[Task] = []  # change requests raised in the window
    declined: set[str] = set()  # keys of declined change requests
    raid: list[RaidItem] = []  # open items
    pending_plans: list[Task] = []  # plan drafts waiting for a lead


def _in_window(d: date | None, since: date, today: date) -> bool:
    return d is not None and since <= d <= today


async def gather(
    cfg: TeamConfig,
    adapter: TrackerAdapter,
    graph: DependencyGraph,
    today: date,
    lead: str,
    *,
    raid_items: list[RaidItem],
    baselines: dict[str | None, Baseline],
    signing_key: str | bytes | None = None,
) -> Inputs:
    since = today - timedelta(days=WINDOW_DAYS)

    def mine(t: Task) -> bool:
        return lead in cfg.leads_of(t.ref.source)

    everything = [t for t in await adapter.list_tasks(cfg.scope, include_closed=True) if mine(t)]
    finished = [
        t
        for t in everything
        if t.status is TaskStatus.DONE
        and records.record_type(t, cfg) is None
        and t.updated_at is not None
        and _in_window(t.updated_at.date(), since, today)
    ]
    howtos = 0
    for t in finished[:MAX_FETCH]:
        try:
            full = await adapter.get_task(t.ref)
        except TaskNotFoundError:
            continue
        if any(m in c.body for c in full.comments for m in HOWTO_MARKERS):
            howtos += 1
    slips: list[Slip] = []
    taken: date | None = None
    for source, b in baselines.items():
        if lead in cfg.leads_of(source):
            slips += slippage(b, graph, today)
            taken = max(taken, b.taken) if taken else b.taken
    changes = []
    declined: set[str] = set()
    for t in everything:
        if records.record_type(t, cfg) is not RecordType.CHANGE_REQUEST:
            continue
        raised = records.read_block(t.description).get("raised")
        when = raised if isinstance(raised, date) else None
        if when is None and isinstance(raised, str):
            try:
                when = date.fromisoformat(raised)
            except ValueError:
                when = None
        if not _in_window(when, since, today):
            continue
        changes.append(t)
        if t.status is TaskStatus.DONE:
            continue
        try:
            full = await adapter.get_task(t.ref)
        except TaskNotFoundError:
            continue
        if was_declined(full, signing_key):
            declined.add(str(t.ref))
    pending_plans = []
    for t in everything:
        if records.record_type(t, cfg) is RecordType.PLAN_DRAFT and t.status not in CLOSED_STATUSES:
            with contextlib.suppress(TaskNotFoundError):
                if not was_declined(await adapter.get_task(t.ref), signing_key):
                    pending_plans.append(t)
    return Inputs(
        finished=finished,
        howtos=howtos,
        slips=slips,
        baseline=taken,
        changes=changes,
        declined=declined,
        raid=[i for i in raid_items if i.open and mine(i.task)],
        pending_plans=pending_plans,
    )


# ------------------------------------------------------------------- rules


def _number(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(str(value))
    except ValueError:
        return 0.0


def evaluate(inp: Inputs, today: date, lang: str) -> Report:
    t = i18n.texts("health", lang)
    since = today - timedelta(days=WINDOW_DAYS)
    areas: list[Area] = []
    decisions: list[str] = []

    # Schedule: on-time rate and slippage against the baseline.
    dated = [x for x in inp.finished if x.due is not None and x.updated_at is not None]
    on_time = [x for x in dated if x.updated_at and x.due and x.updated_at.date() <= x.due]
    slipped = [s for s in inp.slips if s.days > 0]
    facts, reasons = [], []
    rate: float | None = None
    if dated:
        rate = len(on_time) / len(dated)
        facts.append(t["on_time"].format(pct=round(rate * 100), on=len(on_time), n=len(dated)))
    if inp.baseline is not None:
        facts.append(
            t["milestones"].format(
                n=len(inp.slips), late=len(slipped), date=inp.baseline.isoformat()
            )
        )
    worst = max((s.days for s in slipped), default=0)
    for s in slipped:
        reasons.append(
            t["slip"].format(milestone=s.milestone, days=i18n.plural(lang, "days", s.days))
        )
        decisions.append(t["decide_slip"].format(milestone=s.milestone))
    if rate is not None and rate < 0.85:
        reasons.append(t["low_on_time"].format(pct=round(rate * 100)))
    if not dated and inp.baseline is None:
        rag: Rag = "grey"
        reasons = [t["no_schedule_data"]]
    elif worst > 7 or (rate is not None and rate < 0.6):
        rag = "red"
    elif slipped or (rate is not None and rate < 0.85):
        rag = "amber"
    else:
        rag = "green"
    areas.append(Area(key="schedule", rag=rag, facts=facts, reasons=reasons))

    # Scope: change requests raised in the window.
    approved = [c for c in inp.changes if c.status is TaskStatus.DONE]
    declined = [c for c in inp.changes if str(c.ref) in inp.declined]
    waiting = [
        c for c in inp.changes if c.status not in CLOSED_STATUSES and str(c.ref) not in inp.declined
    ]
    moved = sum(_number(records.read_block(c.description).get("slip_days")) for c in approved)
    effort = sum(_number(records.read_block(c.description).get("effort_hours")) for c in approved)
    facts = [
        t["changes"].format(
            n=len(inp.changes), approved=len(approved), declined=len(declined), waiting=len(waiting)
        )
    ]
    reasons = []
    if approved:
        facts.append(
            t["change_impact"].format(
                hours=round(effort), days=i18n.plural(lang, "days", round(moved))
            )
        )
    if moved > 0:
        reasons.append(t["changes_moved"].format(days=i18n.plural(lang, "days", round(moved))))
    if len(inp.changes) >= 3:
        reasons.append(t["many_changes"].format(n=len(inp.changes)))
    for c in waiting:
        decisions.append(t["decide_change"].format(task=f"{c.ref.label} {c.title}"))
    for p in inp.pending_plans:
        decisions.append(t["decide_plan"].format(task=f"{p.ref.label} {p.title}"))
    if moved > 10 or len(inp.changes) > 5:
        rag = "red"
    elif moved > 0 or len(inp.changes) >= 3:
        rag = "amber"
    else:
        rag = "green"
    areas.append(Area(key="scope", rag=rag, facts=facts, reasons=reasons))

    # Risks: open RAID items.
    high = [i for i in inp.raid if (i.score or 0) >= HIGH_SCORE]
    severe = [i for i in inp.raid if (i.score or 0) >= 20]
    overdue = [i for i in inp.raid if i.review is not None and i.review < today]
    unowned = [i for i in inp.raid if i.unowned]
    ages = [(today - i.raised).days for i in inp.raid if i.raised is not None]
    facts = [t["raid"].format(n=len(inp.raid), high=len(high))]
    if ages:
        facts.append(
            t["risk_age"].format(
                avg=i18n.plural(lang, "days", round(sum(ages) / len(ages))),
                oldest=i18n.plural(lang, "days", max(ages)),
            )
        )
    reasons = []
    if overdue:
        reasons.append(t["overdue_reviews"].format(n=len(overdue)))
    if unowned:
        reasons.append(t["unowned"].format(n=len(unowned)))
    for i in high:
        reasons.append(t["high"].format(task=f"{i.task.ref.label} {i.task.title}", score=i.score))
        if i.unowned:
            decisions.append(t["decide_owner"].format(task=f"{i.task.ref.label} {i.task.title}"))
    if severe or len(high) >= 3:
        rag = "red"
    elif high or overdue or unowned:
        rag = "amber"
    else:
        rag = "green"
    areas.append(Area(key="risks", rag=rag, facts=facts, reasons=reasons))

    # Knowledge: how-tos for finished work.
    if inp.finished:
        share = inp.howtos / len(inp.finished)
        facts = [t["howtos"].format(n=inp.howtos, of=len(inp.finished))]
        reasons = [t["few_howtos"]] if share < 0.3 else []
        rag = "amber" if share < 0.3 else "green"
    else:
        facts, reasons, rag = [], [t["nothing_finished"]], "grey"
    areas.append(Area(key="knowledge", rag=rag, facts=facts, reasons=reasons))

    return Report(since=since, today=today, areas=areas, decisions=decisions[:15])


def render(report: Report, lang: str, name: str) -> tuple[str, str]:
    t = i18n.texts("health", lang)
    lines = [
        t["hello"].format(
            name=name, since=report.since.isoformat(), today=report.today.isoformat()
        ),
        "",
    ]
    for area in report.areas:
        lines.append(f"{RAG_ICON[area.rag]} {t['area_' + area.key]}: {t['rag_' + area.rag]}")
        lines += [f"  • {f}" for f in area.facts]
        lines += [f"  ↳ {r}" for r in area.reasons]
        lines.append("")
    if report.decisions:
        lines.append(t["decisions"])
        lines += [f"  • {d}" for d in report.decisions]
        lines.append("")
    lines.append(t["bye"])
    subject = t["subject"].format(icon=RAG_ICON[report.overall], rag=t["rag_" + report.overall])
    return subject, "\n".join(lines)

"""RAID register (#49): risks, assumptions, issues and dependencies, kept in the tracker.

Each item is an ordinary tracker record (`type:risk`, …, ADR-0003). What the tracker
has no field for lives in the item's editable agent-pm block::

    ```agent-pm
    probability: 3          # 1 (unlikely) … 5 (almost certain)
    impact: 4               # 1 (minor) … 5 (severe)
    mitigation: Order a second supplier quote
    review: 2026-12-14      # when someone should look at it again
    raised: 2026-12-07      # when it entered the register (the agent stamps it)
    trend: ['2026-11-30:6', '2026-12-07:12']   # weekly scores, written by the digest
    ```

The owner is the item's assignee. Score = probability times impact (an issue is already
happening, so its probability counts as 5).

Nothing is remembered outside the tracker: "new" is the `raised` date, "escalating"
is a score above the last weekly `trend` point.

The agent also **proposes risks** from what it already sees: work projected to slip
because of a blocker, and dates on another source that a business date depends on
(seams, e.g. a vendor). Each proposal is a low-risk, audited `type:risk` record that
anyone can close; a closed one is never proposed again (`about` + `signal`).
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from pydantic import BaseModel

from agentic_pm import i18n, records
from agentic_pm.adapters.base import (
    CLOSED_STATUSES,
    AuditMeta,
    BlockWriter,
    Channel,
    NewTask,
    ReadOnlyAdapterError,
    RecordType,
    Task,
    TrackerAdapter,
)
from agentic_pm.knowledge import inert

if TYPE_CHECKING:
    from agentic_pm.actions import Guard
    from agentic_pm.config.team import TeamConfig
    from agentic_pm.engine.dependencies import DependencyGraph
    from agentic_pm.engine.seams import Seam

RAID_KINDS = (RecordType.RISK, RecordType.ASSUMPTION, RecordType.ISSUE, RecordType.DEPENDENCY)
MAX_TREND = 8  # weekly points kept in the block
MAX_PROPOSALS = 5  # per run, so a bad day doesn't flood the register
HIGH_SCORE = 12


class RaidItem(BaseModel):
    task: Task
    kind: RecordType
    probability: int | None = None
    impact: int | None = None
    mitigation: str = ""
    review: date | None = None
    raised: date | None = None
    about: str | None = None
    signal: str | None = None
    trend: list[tuple[date, int]] = []

    @property
    def score(self) -> int | None:
        p = 5 if self.kind is RecordType.ISSUE and self.probability is None else self.probability
        return p * self.impact if p is not None and self.impact is not None else None

    @property
    def open(self) -> bool:
        return self.task.status not in CLOSED_STATUSES

    @property
    def last_score(self) -> int | None:
        return self.trend[-1][1] if self.trend else None

    @property
    def escalating(self) -> bool:
        s, last = self.score, self.last_score
        return s is not None and last is not None and s > last

    @property
    def unowned(self) -> bool:
        return not self.task.assignees

    def review_due(self, today: date) -> bool:
        return self.review is not None and self.review <= today

    def new(self, today: date) -> bool:
        return self.raised is not None and self.raised >= today


def _scale(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        n = int(float(value))
    except ValueError:
        return None
    return n if 1 <= n <= 5 else None


def _date(value: object) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _trend(value: object) -> list[tuple[date, int]]:
    if not isinstance(value, list):
        return []
    out = []
    for point in value:
        when, _, score = str(point).partition(":")
        d = _date(when)
        if d is not None and score.strip().isdigit():
            out.append((d, int(score)))
    return sorted(out)[-MAX_TREND:]


def parse(task: Task, cfg: TeamConfig | None = None) -> RaidItem | None:
    kind = records.record_type(task, cfg)
    if kind not in RAID_KINDS:
        return None
    block = records.read_block(task.description)
    mitigation = block.get("mitigation")
    return RaidItem(
        task=task,
        kind=kind,
        probability=_scale(block.get("probability")),
        impact=_scale(block.get("impact")),
        mitigation=" ".join(str(mitigation).split()) if mitigation else "",
        review=_date(block.get("review")),
        raised=_date(block.get("raised")),
        about=str(block["about"]) if block.get("about") else None,
        signal=str(block["signal"]) if block.get("signal") else None,
        trend=_trend(block.get("trend")),
    )


async def register(
    adapter: TrackerAdapter, cfg: TeamConfig, *, include_closed: bool = False
) -> list[RaidItem]:
    """The whole register, read live, highest score first."""
    tasks = await adapter.list_tasks(cfg.scope, include_closed=include_closed)
    items = [i for t in tasks if (i := parse(t, cfg)) is not None]
    return sorted(items, key=lambda i: (-(i.score or 0), i.task.ref.label))


def led_by(cfg: TeamConfig, lead: str, items: list[RaidItem]) -> list[RaidItem]:
    return [i for i in items if lead in cfg.leads_of(i.task.ref.source)]


def work_only(graph: DependencyGraph, cfg: TeamConfig) -> DependencyGraph:
    """The graph without records: a risk or a plan draft isn't work to be scheduled."""
    if not any(records.record_type(t, cfg) is not None for t in graph.tasks.values()):
        return graph
    return graph.subgraph(lambda t: records.record_type(t, cfg) is None)


# ------------------------------------------------------------------- texts


def line(item: RaidItem, lang: str, names: dict[str, str] | None = None) -> str:
    t = i18n.texts("raid", lang)
    bits = [f"{item.task.ref.label} {item.task.title}"]
    if item.score is not None:
        bits.append(t["score"].format(score=item.score))
    owners = ", ".join((names or {}).get(a.lower(), a) for a in item.task.assignees)
    bits.append(owners or t["no_owner"])
    if item.review is not None:
        bits.append(t["review"].format(date=item.review.isoformat()))
    return " · ".join(bits)


def trend_line(item: RaidItem, lang: str) -> str:
    points = [str(s) for _, s in item.trend]
    if item.score is not None and (not item.trend or item.trend[-1][1] != item.score):
        points.append(str(item.score))
    arrow = ""
    if len(points) > 1:
        a, b = int(points[-2]), int(points[-1])
        arrow = " ↑" if b > a else " ↓" if b < a else ""
    return f"{item.task.ref.label} {item.task.title}: {' → '.join(points)}{arrow}"


def lead_sections(
    items: list[RaidItem], today: date, lang: str, names: dict[str, str]
) -> list[tuple[str, list[str]]]:
    """End-of-day sections: new, escalating, unowned, overdue for review."""
    t = i18n.texts("raid", lang)
    live = [i for i in items if i.open]
    groups = [
        (t["eod_new"], [i for i in live if i.new(today)]),
        (t["eod_escalating"], [i for i in live if i.escalating]),
        (t["eod_unowned"], [i for i in live if i.unowned and not i.new(today)]),
        (t["eod_review"], [i for i in live if i.review is not None and i.review < today]),
    ]
    return [(h, [line(i, lang, names) for i in g]) for h, g in groups if g]


# ----------------------------------------------------------------- writing


def _can_write(guard: Guard) -> bool:
    return guard.adapter.capabilities.writes and isinstance(guard.adapter, BlockWriter)


async def stamp_raised(guard: Guard, items: list[RaidItem], today: date) -> list[RaidItem]:
    """Items someone added by hand have no `raised` date: they're new today. Stamp it,
    so tomorrow they aren't new any more. Without block writes nothing is stamped."""
    if not _can_write(guard):
        return items
    out = []
    for item in items:
        if item.open and item.raised is None:
            meta = AuditMeta(
                actor="agent",
                channel=Channel.SYSTEM,
                reason="RAID: first seen",
                source=item.task.ref.source,
            )
            try:
                task = await guard.update_block(item.task.ref, {"raised": today}, meta)
            except ReadOnlyAdapterError:
                out.append(item)
                continue
            item = item.model_copy(update={"task": task, "raised": today})
        out.append(item)
    return out


async def record_trend(guard: Guard, items: list[RaidItem], today: date) -> int:
    """Add this week's score to each open, scored item's `trend` (weekly digest)."""
    if not _can_write(guard):
        return 0
    n = 0
    for item in items:
        if not item.open or item.score is None or (item.trend and item.trend[-1][0] >= today):
            continue
        points = [*item.trend, (today, item.score)][-MAX_TREND:]
        meta = AuditMeta(
            actor="agent",
            channel=Channel.SYSTEM,
            reason="RAID: weekly score",
            source=item.task.ref.source,
        )
        try:
            await guard.update_block(
                item.task.ref, {"trend": [f"{d.isoformat()}:{s}" for d, s in points]}, meta
            )
        except ReadOnlyAdapterError:
            continue
        n += 1
    return n


async def propose_risks(
    guard: Guard,
    graph: DependencyGraph,
    seams: list[Seam],
    existing: list[RaidItem],
    today: date,
) -> list[Task]:
    """Risks the agent sees in the tracker, as records nobody has to approve.

    `existing` must include closed items: what someone closed stays closed."""
    cfg = guard.cfg
    if not guard.adapter.capabilities.writes or not records.can_create(guard.adapter):
        return []
    seen = {(i.about, i.signal) for i in existing if i.about and i.signal}
    proposals: list[tuple[Task, str, str, str, int, int]] = []  # task, signal, title, body, p, i
    for r in sorted(graph.risks(today), key=lambda r: -r.days_late):
        lang = cfg.ticket_language_of(r.task.ref.source)
        t = i18n.texts("raid", lang)
        downstream = len(graph.downstream(r.task.ref))
        proposals.append(
            (
                r.task,
                f"slip:{r.blocker.ref.label}",
                t["slip_title"].format(task=_title(r.task), days=_days(lang, r.days_late)),
                t["slip_body"].format(
                    task=_title(r.task),
                    blocker=_title(r.blocker),
                    days=_days(lang, r.days_late),
                    finish=r.projected_finish.isoformat(),
                    due=r.task.due.isoformat() if r.task.due else "?",
                ),
                4 if r.reason == "blocker_overdue" else 3,
                4 if r.task.client_facing or downstream else 3,
            )
        )
    for s in seams:
        if not s.at_risk:
            continue
        lang = cfg.ticket_language_of(s.waiting.ref.source)
        t = i18n.texts("raid", lang)
        forecast = s.rollup.forecast if s.rollup and s.rollup.forecast else None
        proposals.append(
            (
                s.waiting,
                f"seam:{s.target.text}",
                t["seam_title"].format(task=_title(s.waiting), target=s.target.text),
                t["seam_body"].format(
                    task=_title(s.waiting),
                    target=s.target.text,
                    due=s.waiting.due.isoformat() if s.waiting.due else "?",
                    forecast=forecast.isoformat() if forecast else t["no_forecast"],
                ),
                4,
                4 if s.waiting.client_facing else 3,
            )
        )
    created: list[Task] = []
    for task, signal, title, body, p, i in proposals:
        about = task.ref.label
        if (about, signal) in seen or len(created) >= MAX_PROPOSALS:
            continue
        seen.add((about, signal))
        source = task.ref.source
        lang = cfg.ticket_language_of(source)
        meta = AuditMeta(
            actor="agent",
            channel=Channel.SYSTEM,
            reason="RAID: risk seen in the tracker",
            source=source,
        )
        fields: records.Fields = {
            "probability": p,
            "impact": i,
            "mitigation": i18n.texts("raid", lang)["mitigation_hint"],
            "review": today + timedelta(days=7),
            "raised": today,
            "about": about,
            "signal": signal,
        }
        try:
            created.append(
                await guard.create(
                    source or task.ref.project,
                    NewTask(title=title[:200], description=body, type=RecordType.RISK),
                    meta,
                    fields=fields,
                )
            )
        except ReadOnlyAdapterError:
            break
    return created


def _title(task: Task) -> str:
    return f"{task.ref.label} {' '.join(inert(task.title).split())}"


def _days(lang: str, n: int) -> str:
    return i18n.plural(lang, "days", n)

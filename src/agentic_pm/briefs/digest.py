"""Lead rituals: end-of-day note and weekly digest (EN/DE, friendly, no noise).

Both are computed live from the tracker; nothing is remembered between runs.
`updated_at` from the tracker tells what happened today / this week.
"""

from __future__ import annotations

from datetime import date, timedelta

from agentic_pm import i18n, quality, raid
from agentic_pm.adapters.base import Task, TaskStatus, TrackerAdapter
from agentic_pm.baselines import Baseline, render_slips, slippage
from agentic_pm.briefs.gap_text import render_readiness
from agentic_pm.briefs.morning import display_names, lead_view, person_key, plural, texts
from agentic_pm.config.team import TeamConfig
from agentic_pm.engine.capacity import find_collisions
from agentic_pm.engine.completeness import check_completeness
from agentic_pm.engine.dependencies import DependencyGraph
from agentic_pm.raid import RaidItem


def _t(lang: str) -> i18n.Texts:
    return i18n.texts("digest", lang)


def _label(t: Task) -> str:
    return f"{t.ref.label} {t.title}"


def _block(heading: str, items: list[str]) -> list[str]:
    return [heading, *[f"  • {i}" for i in items], ""] if items else []


def _led(cfg: TeamConfig, lead: str, tasks: list[Task]) -> list[Task]:
    return [t for t in tasks if lead in cfg.leads_of(t.ref.source)]


def _done_since(tasks: list[Task], since: date) -> list[Task]:
    return [
        t
        for t in tasks
        if t.status is TaskStatus.DONE and t.updated_at is not None and t.updated_at.date() >= since
    ]


async def end_of_day(
    cfg: TeamConfig,
    adapter: TrackerAdapter,
    graph: DependencyGraph,
    today: date,
    lead: str,
    raid_items: list[RaidItem] | None = None,
) -> tuple[str, str] | None:
    """(subject, text) for one lead, or None if nothing needs attention (no noise)."""
    lang = cfg.language_of(lead)
    t = _t(lang)
    graph = lead_view(cfg, graph, lead)
    everything = _led(cfg, lead, await adapter.list_tasks(cfg.scope, include_closed=True))
    closed = _done_since(everything, today)
    unowned = [x for x in graph.tasks.values() if x.due and x.due < today and not x.assignees]
    urgent = [r for r in graph.risks(today) if r.reason == "blocker_overdue"]
    collisions = find_collisions(graph, today, horizon_days=3, who=person_key(cfg))
    names = display_names(cfg)
    raid_sections = raid.lead_sections(raid.led_by(cfg, lead, raid_items or []), today, lang, names)
    attention = len(unowned) + len(urgent) + len(collisions) + sum(len(i) for _, i in raid_sections)
    if attention == 0:
        return None
    lines = [t["eod_hello"].format(name=cfg.display_name(lead)), ""]
    lines += _block(t["eod_unowned"], [_label(x) for x in unowned])
    lines += _block(
        t["eod_urgent"],
        [
            t["late"].format(
                task=_label(r.task),
                days=plural(lang, "days", r.days_late),
                blocker=_label(r.blocker),
            )
            for r in urgent
        ],
    )
    lines += _block(
        t["eod_collisions"],
        [
            t["collision"].format(
                who=names.get(c.login.lower(), c.login),
                tasks=", ".join(x.ref.label for x in c.tasks),
                by=c.by.isoformat(),
            )
            for c in collisions
        ],
    )
    for heading, items in raid_sections:
        lines += _block(heading, items)
    lines += _block(t["eod_closed"], [_label(x) for x in closed])
    lines.append(t["eod_bye"])
    return t["eod_subject"].format(n=attention), "\n".join(lines)


def critical_line(graph: DependencyGraph, today: date, lang: str) -> str | None:
    """The chain with the least buffer, if it has at least two links."""
    chain = graph.critical_path(today)
    if len(chain) < 2:
        return None
    t = i18n.texts("baseline", lang)
    slack = graph.float_days(today).get(str(chain[-1].ref), 0)
    if slack > 0:
        note = t["buffer"].format(days=plural(lang, "days", slack))
    elif slack == 0:
        note = t["no_buffer"]
    else:
        note = t["late"].format(days=plural(lang, "days", -slack))
    return t["critical"].format(chain=" → ".join(_label(x) for x in chain) + f" · {note}")


async def weekly_digest(
    cfg: TeamConfig,
    adapter: TrackerAdapter,
    graph: DependencyGraph,
    today: date,
    lead: str,
    raid_items: list[RaidItem] | None = None,
    baselines: dict[str | None, Baseline] | None = None,
) -> tuple[str, str]:
    lang = cfg.language_of(lead)
    t = _t(lang)
    tr = texts(lang)
    graph = lead_view(cfg, graph, lead)
    everything = _led(cfg, lead, await adapter.list_tasks(cfg.scope, include_closed=True))
    closed = _done_since(everything, today - timedelta(days=7))
    upcoming = sorted(
        (x for x in graph.tasks.values() if x.due and today < x.due <= today + timedelta(days=7)),
        key=lambda x: (x.due or today, x.ref.id),
    )
    risks = graph.risks(today)
    collisions = find_collisions(graph, today, who=person_key(cfg))
    cycles = graph.cycles()
    overdue = [x for x in graph.tasks.values() if x.due and x.due < today]
    names = display_names(cfg)

    lines = [t["wk_hello"].format(name=cfg.display_name(lead)), ""]
    lines += _block(t["wk_closed"], [_label(x) for x in closed])
    lines += _block(
        t["wk_risks"],
        [
            tr["risk"].format(
                task=_label(r.task),
                days=plural(lang, "days", r.days_late),
                blocker=_label(r.blocker),
                why=tr[f"why_{r.reason}"],
                d=r.proposed_due.isoformat(),
            )
            for r in risks
        ],
    )
    lines += _block(
        t["wk_collisions"],
        [
            t["collision"].format(
                who=names.get(c.login.lower(), c.login),
                tasks=", ".join(x.ref.label for x in c.tasks),
                by=c.by.isoformat(),
            )
            for c in collisions
        ],
    )
    lines += _block(t["wk_cycles"], [" → ".join(r.label for r in c) for c in cycles])
    if critical := critical_line(graph, today, lang):
        lines += [critical, ""]
    for source, baseline in sorted((baselines or {}).items(), key=lambda b: b[0] or ""):
        if lead not in cfg.leads_of(source):
            continue
        heading, items = render_slips(slippage(baseline, graph, today), baseline, lang)
        lines += _block(heading, items)
    scored = [i for i in raid.led_by(cfg, lead, raid_items or []) if i.open and i.score is not None]
    lines += _block(
        i18n.texts("raid", lang)["wk_trend"], [raid.trend_line(i, lang) for i in scored[:10]]
    )
    lines += _block(
        i18n.texts("quality", lang)["heading"], quality.sections(everything, cfg, today, lang)
    )
    lines += _block(
        t["wk_next"], [f"{_label(x)} ({x.due.isoformat() if x.due else ''})" for x in upcoming]
    )
    if overdue:
        lines += [t["wk_overdue"].format(n=len(overdue)), ""]
    report = check_completeness(cfg, graph)
    if report.gaps or report.backlog:  # the weekly place for the backlog line
        heading, items = render_readiness(report, lang)
        lines += _block(heading, items)
    if not risks and not collisions and not cycles:
        lines += [t["wk_calm"], ""]
    lines.append(t["wk_bye"])
    return t["wk_subject"].format(done=len(closed), risks=len(risks)), "\n".join(lines)

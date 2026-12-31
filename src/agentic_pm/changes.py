"""Change control (#50): new scope → change request with its timeline impact → a lead decides.

When someone asks for more on a task ("could you also add …"), in any channel, the
Knowledge Extractor classifies it as `scope_change`. Instead of only telling the
leads, the agent now writes a `type:change-request` record:

* the request in the requester's own words (quoted, untrusted),
* its **timeline impact**: a what-if over the dependency graph. The new work is
  scheduled from today, the task it extends waits for it, and whatever waits for that
  task is listed when its date would be overtaken. Capacity collisions are named too.
* the new work as a plan (the WBS generator's model step and guard), in the same
  `agent-pm-plan` block as a plan draft.

The leads get one approval link (`Guard.propose_plan`). **No work item exists before
a lead approves**; on approval the items are created like a plan draft's, and the
task the request was about is linked to wait for them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING

from agentic_pm import i18n
from agentic_pm.adapters._text import format_hours
from agentic_pm.adapters.base import AuditMeta, RecordType, Task
from agentic_pm.audit import audit_meta_in
from agentic_pm.engine.capacity import working_days
from agentic_pm.engine.dependencies import DependencyGraph
from agentic_pm.knowledge import inert
from agentic_pm.wbs import WbsResult, collision_notes, generate_wbs, schedule_plan, team_context

if TYPE_CHECKING:
    from agentic_pm.actions import Guard, Outcome
    from agentic_pm.config.team import TeamConfig
    from agentic_pm.llm.base import LLMProvider
    from agentic_pm.plans import Plan


@dataclass
class Impact:
    effort_hours: float
    items: int
    done_by: date  # when the new work could be finished, starting today
    due: date | None  # the affected task's due date today
    new_due: date | None = None  # set when the task would have to move
    slip_days: int = 0  # working days the task moves
    waiting: list[Task] = field(default_factory=list)  # downstream tasks overtaken by new_due
    capacity: list[str] = field(default_factory=list)  # collision notes


def assess(
    plan: Plan,
    task: Task,
    graph: DependencyGraph,
    cfg: TeamConfig,
    today: date,
) -> tuple[Plan, Impact]:
    """What-if: the new work starts today and `task` waits for it. Deterministic."""
    source = task.ref.source
    sched = schedule_plan(plan, today, existing_graph=graph, cfg=cfg, source=source)
    impact = Impact(
        effort_hours=sum(i.estimate_hours or 0 for i in plan.items),
        items=len(plan.items),
        done_by=sched.project_end,
        due=task.due,
        capacity=collision_notes(sched, cfg, cfg.ticket_language_of(source)),
    )
    if task.due is not None and sched.project_end > task.due:
        impact.new_due = sched.project_end
        impact.slip_days = working_days(task.due + timedelta(days=1), sched.project_end)
        if str(task.ref) in graph.tasks:
            impact.waiting = [
                t
                for t in graph.downstream(task.ref)
                if t.due is not None and t.due <= impact.new_due
            ]
    return sched.plan, impact


def summary(impact: Impact, task: Task, lang: str) -> str:
    """One line for the leads: effort and what moves."""
    t = i18n.texts("change", lang)
    label = task.ref.label
    parts = [_effort(impact, lang)]
    if impact.new_due is not None and impact.due is not None:
        parts.append(
            t["slips"].format(
                task=label,
                due=impact.due.isoformat(),
                new_due=impact.new_due.isoformat(),
                days=i18n.plural(lang, "workdays", impact.slip_days),
            )
        )
    elif impact.due is not None:
        parts.append(t["fits"].format(task=label, due=impact.due.isoformat()))
    else:
        parts.append(t["no_due"].format(task=label))
    return " ".join(parts)


def render_request(
    request: str, task: Task, impact: Impact, lang: str, *, requester: str, channel: str
) -> str:
    """The change request's own part, above the plan: the words, then the impact."""
    t = i18n.texts("change", lang)
    quoted = "\n".join(f"> {line}" if line else ">" for line in inert(request).strip().splitlines())
    about = f"{task.ref.label} {_one_line(inert(task.title))}"
    lines = [
        f"### {t['title']}",
        "",
        quoted,
        "",
        t["requested"].format(name=requester, channel=channel, task=about),
        "",
        f"#### {t['impact']}",
        "",
        "- " + _effort(impact, lang),
        f"- {t['done_by'].format(date=impact.done_by.isoformat())}",
    ]
    if impact.new_due is not None and impact.due is not None:
        lines.append(
            "- "
            + t["slips"].format(
                task=about,
                due=impact.due.isoformat(),
                new_due=impact.new_due.isoformat(),
                days=i18n.plural(lang, "workdays", impact.slip_days),
            )
        )
    elif impact.due is not None:
        lines.append("- " + t["fits"].format(task=about, due=impact.due.isoformat()))
    else:
        lines.append("- " + t["no_due"].format(task=about))
    if impact.waiting:
        waiting = ", ".join(
            f"{w.ref.label} {_one_line(inert(w.title))} ({w.due.isoformat() if w.due else '?'})"
            for w in impact.waiting[:10]
        )
        lines.append("- " + t["waiting"].format(task=task.ref.label, tasks=waiting))
    lines += [f"- {t['capacity']} {_one_line(note)}" for note in impact.capacity]
    return "\n".join(lines)


def _effort(impact: Impact, lang: str) -> str:
    return i18n.texts("change", lang)["effort"].format(
        hours=format_hours(impact.effort_hours),
        items=i18n.plural(lang, "work_items", impact.items),
    )


def declined(task: Task, signing_key: str | bytes | None = None) -> bool:
    """Did a lead say no to this change request or plan draft? Only the agent's own
    signed note counts. `task` must come with its comments (`get_task`)."""
    return any(
        "🙅" in c.body and audit_meta_in(c.body, signing_key) is not None for c in task.comments
    )


def _one_line(text: str) -> str:
    return " ".join(text.split())


async def propose_change(
    guard: Guard,
    provider: LLMProvider | None,
    request: str,
    task: Task,
    meta: AuditMeta,
    *,
    requester: str,
    channel: str,
    today: date | None = None,
) -> tuple[WbsResult, Impact, Outcome]:
    """Write the change request for `task` and ask its leads. Creates no work items."""
    cfg = guard.cfg
    source = task.ref.source
    lang = cfg.ticket_language_of(source)
    goal = f"{request.strip()}\n\n(Change to {task.ref.label} {_one_line(task.title)})"
    wbs = await generate_wbs(
        provider,
        goal,
        ticket_language=lang,
        team=team_context(cfg, source),
        valid_owners={h for h in cfg.people if cfg.belongs(h, source)},
    )
    project = source or task.ref.project
    graph = await DependencyGraph.build(guard.adapter, project)
    if cfg.multi:
        graph = graph.subgraph(lambda t: t.ref.source == source)
    plan, impact = assess(wbs.plan, task, graph, cfg, today or date.today())
    outcome = await guard.propose_plan(
        project,
        plan,
        meta,
        kind=RecordType.CHANGE_REQUEST,
        preamble=render_request(request, task, impact, lang, requester=requester, channel=channel),
        fields={
            "affects": task.ref.id,
            "impact": summary(impact, task, lang),
            "raised": today or date.today(),
            "effort_hours": impact.effort_hours,
            "slip_days": impact.slip_days,
        },
    )
    return wbs, impact, outcome

"""WBS generator (#48): goal → validated Plan draft, deterministic schedule, and approval.

One focused local-model call proposes milestones, work items with acceptance criteria,
rough estimates, dependencies and open questions in `project.ticket_language`.
A deterministic guard rejects cycles, invented IDs/people, missing milestones,
implausible estimates and wrong-language output; if retries still fail, the agent
falls back to a minimal skeleton + open questions rather than proposing a weak plan.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from agentic_pm import i18n
from agentic_pm.adapters.base import AuditMeta, Edge, Task, TaskRef, TaskStatus
from agentic_pm.briefs.morning import person_key
from agentic_pm.engine.capacity import Collision, find_collisions, working_days
from agentic_pm.engine.dependencies import HOURS_PER_DAY, DependencyGraph
from agentic_pm.knowledge import TICKET_ID, detect_language
from agentic_pm.llm.base import ChatMessage, LLMError, LLMProvider
from agentic_pm.messages import language_name
from agentic_pm.plans import (
    MAX_ITEMS,
    MAX_MILESTONES,
    Plan,
    PlanItem,
    PlanMilestone,
    render_draft,
)

if TYPE_CHECKING:
    from agentic_pm.actions import Guard, Outcome
    from agentic_pm.config.team import TeamConfig

MIN_ESTIMATE_HOURS = 0.5
MAX_ESTIMATE_HOURS = 160.0
MAX_GOAL = 8000  # characters of goal text sent to the model

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "goal": {"type": "string"},
        "milestones": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["key", "title", "description"],
                "additionalProperties": False,
            },
        },
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "acceptance": {"type": "array", "items": {"type": "string"}},
                    "milestone": {"type": "string"},
                    "owner": {"type": ["string", "null"]},
                    "estimate_hours": {"type": "number"},
                    "blocked_by": {"type": "array", "items": {"type": "string"}},
                },
                "required": [
                    "key",
                    "title",
                    "description",
                    "acceptance",
                    "milestone",
                    "owner",
                    "estimate_hours",
                    "blocked_by",
                ],
                "additionalProperties": False,
            },
        },
        "questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["goal", "milestones", "items", "questions"],
    "additionalProperties": False,
}


# ------------------------------------------------------------------ prompting


def build_messages(
    goal_text: str,
    ticket_language: str,
    team: list[dict[str, str]],
    *,
    feedback: list[str] | None = None,
) -> list[ChatMessage]:
    lang = language_name(ticket_language, "en")
    system = (
        "You turn a project goal into a concise work breakdown structure (WBS) as JSON.\n"
        f"Write goal, milestone titles/descriptions, work item titles/descriptions, "
        f"acceptance criteria and open questions in {lang}, translating if the goal is in "
        "another language.\n"
        "Rules:\n"
        "- Keys must match ^[a-z][a-z0-9-]{0,15}$ (e.g. m1, m2, t1, t2).\n"
        "- Put every work item in one of the milestones.\n"
        "- Give each item concrete acceptance criteria, an estimate_hours (0.5..160) and "
        "blocked_by keys where work genuinely depends on earlier items (no cycles).\n"
        "- Set owner only to a handle from the provided team list, or null if unclear; "
        "never invent people or #ticket numbers.\n"
        "- Add open questions for missing scope, constraints, external dependencies or success "
        "criteria."
    )
    if feedback:
        system += "\nPrevious draft had these issues — fix all of them:\n- " + "\n- ".join(feedback)
    payload = {
        "goal": goal_text[:MAX_GOAL],
        "ticket_language": ticket_language,
        "team": team,
    }
    return [
        ChatMessage(role="system", content=system),
        ChatMessage(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def team_context(cfg: TeamConfig, source: str | None = None) -> list[dict[str, str]]:
    return [
        {"handle": handle, "role": person.role or "member"}
        for handle, person in sorted(cfg.people.items())
        if cfg.belongs(handle, source)
    ]


# ---------------------------------------------------------------------- guard


def check_plan(
    plan: Plan,
    *,
    goal_text: str,
    ticket_language: str,
    valid_owners: set[str] | None = None,
) -> list[str]:
    """Deterministic checks before a generated plan becomes a draft."""
    problems: list[str] = []
    if not plan.milestones:
        problems.append("no milestones")
    elif len(plan.milestones) > MAX_MILESTONES:
        problems.append(f"too many milestones ({len(plan.milestones)} > {MAX_MILESTONES})")
    if len(plan.items) > MAX_ITEMS:
        problems.append(f"too many items ({len(plan.items)} > {MAX_ITEMS})")
    missing_ms = [i.key for i in plan.items if i.milestone is None]
    if missing_ms:
        problems.append(f"items without milestone: {', '.join(missing_ms)}")
    bad_est = [
        i.key
        for i in plan.items
        if i.estimate_hours is None
        or i.estimate_hours < MIN_ESTIMATE_HOURS
        or i.estimate_hours > MAX_ESTIMATE_HOURS
    ]
    if bad_est:
        problems.append(
            f"implausible or missing estimates ({MIN_ESTIMATE_HOURS}..{MAX_ESTIMATE_HOURS}h): "
            f"{', '.join(bad_est)}"
        )
    if valid_owners is not None:
        unknown_owners = sorted(
            {i.owner for i in plan.items if i.owner and i.owner not in valid_owners}
        )
        if unknown_owners:
            problems.append(f"invented owners: {', '.join(unknown_owners)}")

    texts = [
        plan.goal,
        *(m.title for m in plan.milestones),
        *(m.description for m in plan.milestones),
        *(i.title for i in plan.items),
        *(i.description for i in plan.items),
        *(a for i in plan.items for a in i.acceptance),
    ]
    known_ids = set(TICKET_ID.findall(goal_text))
    invented_ids = {tid for text in texts for tid in TICKET_ID.findall(text)} - known_ids
    if invented_ids:
        problems.append(f"invented ticket ids: {sorted('#' + i for i in invented_ids)}")

    prose = " ".join(t for t in texts if t.strip())
    detected = detect_language(prose)
    target = ticket_language.split("-")[0]
    if detected and target in i18n.words_by_language("stopwords") and detected != target:
        problems.append(f"written in {detected}, expected {target}")

    try:
        render_draft(plan, ticket_language)
    except ValueError as e:
        problems.append(str(e))
    return problems


def skeleton_plan(goal_text: str, ticket_language: str) -> Plan:
    """Fallback when the model cannot produce a valid WBS: one milestone + clarifying item."""
    t = i18n.texts("wbs", ticket_language)
    clean_goal = " ".join(goal_text.split()) or t["default_goal"]
    if len(clean_goal) > 2000:
        clean_goal = clean_goal[:1997].rstrip() + "…"
    questions = [t["q_scope"], t["q_target_date"], t["q_success"]]
    return Plan(
        goal=clean_goal,
        milestones=[PlanMilestone(key="m1", title=t["skeleton_milestone"][:120])],
        items=[
            PlanItem(
                key="clarify",
                title=t["skeleton_item"][:200],
                description=t["skeleton_description"],
                acceptance=[t["skeleton_acceptance"]],
                milestone="m1",
                estimate_hours=2.0,
            )
        ],
        questions=questions,
    )


# ----------------------------------------------------------------- generation


@dataclass
class WbsResult:
    plan: Plan
    skeleton: bool = False
    problems: list[str] = field(default_factory=list)


async def generate_wbs(
    provider: LLMProvider | None,
    goal_text: str,
    *,
    ticket_language: str,
    team: list[dict[str, str]] | None = None,
    valid_owners: set[str] | None = None,
    max_attempts: int = 2,
) -> WbsResult:
    """Draft a WBS with the local model, retrying once with guard feedback, else skeleton."""
    if provider is None:
        return WbsResult(
            plan=skeleton_plan(goal_text, ticket_language), skeleton=True, problems=["no llm"]
        )

    feedback: list[str] = []
    team_list = team or []
    for _ in range(max_attempts):
        try:
            out = await provider.complete(
                build_messages(goal_text, ticket_language, team_list, feedback=feedback or None),
                json_schema=SCHEMA,
                max_tokens=2000,
            )
            plan = Plan.model_validate(json.loads(out.text))
        except ValidationError as e:
            feedback = [
                f"invalid plan: {'.'.join(str(x) for x in err['loc'])} {err['msg']}"[:200]
                for err in e.errors()[:5]
            ]
            continue
        except (LLMError, ValueError) as e:
            feedback = [f"invalid plan structure: {str(e).splitlines()[0][:200]}"]
            continue
        problems = check_plan(
            plan,
            goal_text=goal_text,
            ticket_language=ticket_language,
            valid_owners=valid_owners,
        )
        if not problems:
            return WbsResult(plan=plan, skeleton=False)
        feedback = problems
    return WbsResult(
        plan=skeleton_plan(goal_text, ticket_language),
        skeleton=True,
        problems=feedback,
    )


# ------------------------------------------------------- deterministic schedule


def _next_workday(d: date) -> date:
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _prev_workday(d: date) -> date:
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _add_workdays(start: date, days: int) -> date:
    cur = _next_workday(start)
    left = days
    while left > 0:
        cur = _next_workday(cur + timedelta(days=1))
        left -= 1
    return cur


def _sub_workdays(end: date, days: int) -> date:
    cur = _prev_workday(end)
    left = days
    while left > 0:
        cur = _prev_workday(cur - timedelta(days=1))
        left -= 1
    return cur


@dataclass
class ScheduleResult:
    plan: Plan
    critical_path: list[str]
    project_end: date
    float_days: dict[str, int]
    collisions: list[Collision]


def schedule_plan(
    plan: Plan,
    start_date: date,
    *,
    existing_graph: DependencyGraph | None = None,
    cfg: TeamConfig | None = None,
    source: str | None = None,
) -> ScheduleResult:
    """Forward & backward pass over dependencies and estimates, plus capacity check."""
    ordered = plan.order()
    dependents: dict[str, list[str]] = {i.key: [] for i in ordered}
    for item in ordered:
        for b in item.blocked_by:
            dependents[b].append(item.key)

    es: dict[str, date] = {}
    ef: dict[str, date] = {}
    dur: dict[str, int] = {}
    for item in ordered:
        d = max(1, math.ceil((item.estimate_hours or HOURS_PER_DAY) / HOURS_PER_DAY))
        dur[item.key] = d
        start = (
            _next_workday(start_date)
            if not item.blocked_by
            else _next_workday(max(ef[b] for b in item.blocked_by) + timedelta(days=1))
        )
        es[item.key] = start
        ef[item.key] = _add_workdays(start, d - 1)

    project_end = max(ef.values())
    ls: dict[str, date] = {}
    lf: dict[str, date] = {}
    float_days: dict[str, int] = {}
    for item in reversed(ordered):
        deps = dependents[item.key]
        end = (
            project_end if not deps else _prev_workday(min(ls[k] for k in deps) - timedelta(days=1))
        )
        lf[item.key] = end
        ls[item.key] = _sub_workdays(end, dur[item.key] - 1)
        float_days[item.key] = max(0, working_days(ef[item.key], end) - 1)

    critical = [item.key for item in ordered if float_days[item.key] == 0]
    new_items = [item.model_copy(update={"due": ef[item.key]}) for item in plan.items]
    new_milestones = [
        m.model_copy(
            update={
                "due": max(
                    (ef[i.key] for i in plan.items if i.milestone == m.key),
                    default=m.due,
                )
            }
        )
        for m in plan.milestones
    ]
    scheduled = plan.model_copy(update={"items": new_items, "milestones": new_milestones})

    # Capacity collision check combining existing open work + proposed items.
    tasks: list[Task] = list(existing_graph.tasks.values()) if existing_graph else []
    edges: list[Edge] = []
    if existing_graph:
        for t in existing_graph.tasks.values():
            for up in existing_graph.blockers(t.ref):
                edges.append(Edge(source=up.ref, target=t.ref))
    refs: dict[str, TaskRef] = {}
    for item in scheduled.items:
        ref = TaskRef(tracker="plan", project=source or "draft", id=item.key, source=source)
        refs[item.key] = ref
        assignees: list[str] = []
        if item.owner:
            if cfg is not None and item.owner in cfg.people and cfg.belongs(item.owner, source):
                assignees = [cfg.people[item.owner].login(item.owner, source)]
            else:
                assignees = [item.owner]
        tasks.append(
            Task(
                ref=ref,
                title=item.title,
                status=TaskStatus.OPEN,
                assignees=assignees,
                due=item.due,
                estimate_hours=item.estimate_hours,
            )
        )
    for item in scheduled.items:
        for b in item.blocked_by:
            edges.append(Edge(source=refs[b], target=refs[item.key]))

    combined = DependencyGraph(tasks, edges)
    who = person_key(cfg) if cfg is not None else (lambda _t, login: login.lower())
    horizon = max(14, (project_end - start_date).days + 1)
    # Only collisions the plan adds to: existing overload is the briefs' job, not the draft's.
    collisions = [
        c
        for c in find_collisions(combined, start_date, horizon_days=horizon, who=who)
        if any(x.ref.tracker == "plan" for x in c.tasks)
    ]
    return ScheduleResult(
        plan=scheduled,
        critical_path=critical,
        project_end=project_end,
        float_days=float_days,
        collisions=collisions,
    )


# ------------------------------------------------------- draft + sponsor flow


def extract_goal_command(text: str) -> str | None:
    """The goal if a message starts with `/plan …` or `plan: …` (also `Plan:`), else None."""
    m = re.match(r"^(?:/plan\b|plan:)\s*(.+)$", text.strip(), re.I | re.S)
    return m.group(1).strip() if m else None


def goal_of(subject: str, text: str) -> str | None:
    """A plan request in a message: `/plan …` in the text, or an email subject `Plan: …`
    (then the subject is the goal's first line and the body the rest)."""
    if (goal := extract_goal_command(text)) is not None:
        return goal
    if (head := extract_goal_command(subject)) is not None:
        return f"{head}\n\n{text.strip()}".strip()
    return None


def collision_notes(sched: ScheduleResult, cfg: TeamConfig, lang: str) -> list[str]:
    """One open question per capacity collision, so leads see it before approving."""
    note = i18n.texts("wbs", lang)["collision_note"]
    return [
        note.format(
            who=cfg.display_name(c.login) if c.login in cfg.people else c.login,
            tasks=", ".join(x.title if x.ref.tracker == "plan" else x.ref.label for x in c.tasks),
            by=c.by.isoformat(),
        )
        for c in sched.collisions
    ]


def question_lines(plan: Plan) -> str:
    return "\n".join(f"- {q}" for q in plan.questions)


async def draft_and_propose(
    guard: Guard,
    provider: LLMProvider | None,
    goal_text: str,
    meta: AuditMeta,
    *,
    today: date | None = None,
    ask_sponsor: bool = True,
) -> tuple[WbsResult, ScheduleResult, Outcome]:
    """Generate, check, schedule and propose a plan draft for `meta.source`.

    The leads get one approval link (`Guard.propose_plan`). With `ask_sponsor`,
    whoever asked for the plan gets its open questions in their own channel;
    the inbound router sets it to False and puts them into its reply instead.
    """
    cfg = guard.cfg
    source = meta.source
    if cfg.multi and source not in cfg.sources:
        raise ValueError("with several sources, a plan needs one source (meta.source)")
    project = source if cfg.multi and source else cfg.scope
    ticket_lang = cfg.ticket_language_of(source)
    valid_owners = {h for h in cfg.people if cfg.belongs(h, source)}
    wbs = await generate_wbs(
        provider,
        goal_text,
        ticket_language=ticket_lang,
        team=team_context(cfg, source),
        valid_owners=valid_owners,
    )
    start = today or date.today()
    graph = await DependencyGraph.build(guard.adapter, project)
    if cfg.multi:
        graph = graph.subgraph(lambda t: t.ref.source == source)
    sched = schedule_plan(wbs.plan, start, existing_graph=graph, cfg=cfg, source=source)

    plan = sched.plan
    if sched.collisions:
        questions = [*plan.questions, *collision_notes(sched, cfg, ticket_lang)][:20]
        plan = plan.model_copy(update={"questions": questions})
        sched.plan = plan

    outcome = await guard.propose_plan(project, plan, meta)

    if ask_sponsor and plan.questions and meta.actor in cfg.people and outcome.task is not None:
        lang = cfg.language_of(meta.actor)
        t = i18n.texts("wbs", lang)
        label = outcome.task.ref.label
        chat = meta.channel.value in ("matrix", "signal")
        await guard.notifier.notify(
            meta.actor,
            "" if chat else t["sponsor_subject"].format(label=label, goal=_short(plan.goal)),
            t["sponsor_body"].format(
                name=cfg.display_name(meta.actor), label=label, questions=question_lines(plan)
            ),
            ref=outcome.task.ref,
            channel=meta.channel.value
            if meta.channel.value in ("email", "matrix", "signal")
            else None,
        )
    return wbs, sched, outcome


def _short(text: str, limit: int = 60) -> str:
    one = " ".join(text.split())
    return one if len(one) <= limit else one[: limit - 1].rstrip() + "…"

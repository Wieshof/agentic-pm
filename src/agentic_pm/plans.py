"""Plan drafts: a whole plan as one tracker item, approved with one link (Phase 4.0).

A plan can have dozens of items, far too many for an approval link. So the draft
lives in the tracker as one `type:plan-draft` item: a readable plan for people,
and below it an `agent-pm-plan` block with the same plan as YAML. The YAML block
is what gets created; the readable part is written from it.

The approval link carries only the draft and a hash of its plan (`Plan.digest`).
People may edit the YAML before a lead approves. If the plan changed since the
link was sent, approving creates nothing and sends a fresh request for the
current version, so nobody approves content they haven't seen.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from typing import Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agentic_pm import i18n
from agentic_pm.adapters._text import format_hours
from agentic_pm.knowledge import inert

MAX_PLAN = 60_000  # GitHub allows 65,536 characters per issue body
MAX_MILESTONES = 20
MAX_ITEMS = 100
_BLOCK = re.compile(r"```agent-pm-plan[ \t]*\r?\n(.*?)```", re.S)
Key = str


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


_KEY = Field(pattern=r"^[a-z][a-z0-9-]{0,15}$")


class PlanMilestone(_Model):
    key: Key = _KEY
    title: str = Field(min_length=1, max_length=120)
    due: date | None = None
    description: str = Field(default="", max_length=2000)


class PlanItem(_Model):
    key: Key = _KEY
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=4000)
    acceptance: list[str] = Field(default_factory=list, max_length=20)
    milestone: Key | None = None
    owner: str | None = Field(default=None, description="team.yaml handle")
    due: date | None = None
    estimate_hours: float | None = Field(default=None, gt=0, le=2000)
    blocked_by: list[Key] = Field(default_factory=list, max_length=20)


class Plan(_Model):
    goal: str = Field(min_length=1, max_length=2000)
    milestones: list[PlanMilestone] = Field(default_factory=list, max_length=MAX_MILESTONES)
    items: list[PlanItem] = Field(min_length=1, max_length=MAX_ITEMS)
    questions: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        keys = [m.key for m in self.milestones] + [i.key for i in self.items]
        if dupes := sorted({k for k in keys if keys.count(k) > 1}):
            raise ValueError(f"keys used twice: {', '.join(dupes)}")
        milestones = {m.key for m in self.milestones}
        items = {i.key for i in self.items}
        for item in self.items:
            if item.milestone is not None and item.milestone not in milestones:
                raise ValueError(f"{item.key}: unknown milestone {item.milestone}")
            if unknown := [b for b in item.blocked_by if b not in items]:
                raise ValueError(f"{item.key}: unknown blocked_by {', '.join(unknown)}")
        self.order()  # raises on a cycle
        return self

    def order(self) -> list[PlanItem]:
        """Items so that every item comes after what blocks it."""
        by_key = {i.key: i for i in self.items}
        done: list[PlanItem] = []
        state: dict[str, int] = {}  # 1 = visiting, 2 = done

        def visit(key: str, path: tuple[str, ...]) -> None:
            if state.get(key) == 2:
                return
            if state.get(key) == 1:
                raise ValueError(f"dependency cycle: {' → '.join([*path, key])}")
            state[key] = 1
            for b in by_key[key].blocked_by:
                visit(b, (*path, key))
            state[key] = 2
            done.append(by_key[key])

        for item in self.items:
            visit(item.key, ())
        return done

    def digest(self) -> str:
        """Hash of exactly what would be created (the readable text doesn't count)."""
        raw = json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def milestone(self, key: str | None) -> PlanMilestone | None:
        return next((m for m in self.milestones if m.key == key), None)


def plan_groups(plan: Plan, other: str) -> list[tuple[str, list[PlanItem]]]:
    """Items by milestone (heading with its date), then the ones without one."""
    out: list[tuple[str, list[PlanItem]]] = []
    for m in plan.milestones:
        due = f" ({m.due.isoformat()})" if m.due else ""
        out.append((f"{m.title}{due}", [i for i in plan.items if i.milestone == m.key]))
    loose = [i for i in plan.items if i.milestone is None]
    if loose:
        out.append((other if plan.milestones else "", loose))
    return out


# ------------------------------------------------------------------ the draft


def _t(lang: str) -> i18n.Texts:
    return i18n.texts("plan", lang)


def _one_line(text: str) -> str:
    return inert(" ".join(text.split()))


def item_description(item: PlanItem, lang: str) -> str:
    """The text a created work item gets."""
    t = _t(lang)
    parts = [inert(item.description.strip())] if item.description.strip() else []
    if item.acceptance:
        parts.append(
            f"**{t['acceptance']}**\n" + "\n".join(f"- [ ] {_one_line(a)}" for a in item.acceptance)
        )
    return "\n\n".join(parts)


def render_draft(plan: Plan, lang: str) -> str:
    """The draft item's description: a readable plan, then the YAML block."""
    t = _t(lang)
    keyed = {i.key: i for i in plan.items}
    lines = [f"### {t['title']}", "", f"**{t['goal']}:** {_one_line(plan.goal)}", ""]

    def item_line(item: PlanItem) -> str:
        bits = [f"- **{_one_line(item.title)}**"]
        meta = []
        if item.owner:
            meta.append(item.owner)
        if item.estimate_hours:
            meta.append(format_hours(item.estimate_hours))
        if item.due:
            meta.append(item.due.isoformat())
        if item.blocked_by:
            names = ", ".join(_one_line(keyed[b].title) for b in item.blocked_by)
            meta.append(f"{t['after']} {names}")
        if meta:
            bits.append(f" ({'; '.join(meta)})")
        return "".join(bits)

    for m in plan.milestones:
        due = f" ({m.due.isoformat()})" if m.due else ""
        lines += [f"#### {_one_line(m.title)}{due}", ""]
        lines += [item_line(i) for i in plan.items if i.milestone == m.key] or ["- …"]
        lines.append("")
    loose = [i for i in plan.items if i.milestone is None]
    if loose:
        if plan.milestones:
            lines += [f"#### {t['other_items']}", ""]
        lines += [item_line(i) for i in loose]
        lines.append("")
    if plan.questions:
        lines += [f"#### {t['questions']}", ""]
        lines += [f"- {_one_line(q)}" for q in plan.questions]
        lines.append("")
    body = yaml.safe_dump(
        plan.model_dump(mode="json", exclude_defaults=True),
        sort_keys=False,
        allow_unicode=True,
        width=1000,
    )
    if "```" in body:
        raise ValueError("a plan can't contain ```")
    lines += [f"_{t['how_to_edit']}_", "", f"```agent-pm-plan\n{body}```"]
    text = "\n".join(lines)
    if len(text) > MAX_PLAN:
        raise ValueError(f"the plan draft is longer than {MAX_PLAN} characters; split it up")
    return text


def read_draft(text: str | None) -> Plan | None:
    """The plan in a draft's YAML block, or None if it's missing, too big or broken."""
    m = _BLOCK.search(text or "")
    if not m or len(m.group(1)) > MAX_PLAN:
        return None
    raw = m.group(1)
    try:
        if any(isinstance(e, yaml.AliasEvent) for e in yaml.parse(raw, Loader=yaml.SafeLoader)):
            return None
        data = yaml.safe_load(raw)
        return Plan.model_validate(data)
    except (yaml.YAMLError, ValidationError, ValueError):
        return None


def draft_problem(text: str | None) -> str | None:
    """Why a draft's YAML block can't be read, in a few words (for people fixing it)."""
    m = _BLOCK.search(text or "")
    if not m:
        return "no agent-pm-plan block"
    if len(m.group(1)) > MAX_PLAN:
        return f"longer than {MAX_PLAN} characters"
    try:
        if any(
            isinstance(e, yaml.AliasEvent) for e in yaml.parse(m.group(1), Loader=yaml.SafeLoader)
        ):
            return "YAML anchors and aliases aren't allowed"
        Plan.model_validate(yaml.safe_load(m.group(1)))
    except ValidationError as e:
        err = e.errors()[0]
        return f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
    except (yaml.YAMLError, ValueError) as e:
        return str(e).splitlines()[0][:200]
    return None

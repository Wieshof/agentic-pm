"""Baselines (#52): what was agreed, so slippage can be measured against it.

A baseline is a JSON file in the repository, `.agent-pm/baselines/YYYY-MM-DD.json`:
the open work items with their dates and milestones at the time, and each
milestone's date (the latest date of its items). The agent never writes it to the
default branch itself. It opens a **pull request**, and the baseline counts once a
lead merges it. So re-baselining always needs a lead's approval, and the history of
baselines is the repository's history (ADR-0003, no agent database).

The agent proposes a baseline when a lead approves a plan draft or a change request,
and on request (`agent-pm baseline --propose`). The weekly digest compares each
milestone's forecast with the latest merged baseline.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date
from typing import TYPE_CHECKING

from pydantic import BaseModel, ValidationError

from agentic_pm import i18n
from agentic_pm.adapters.base import (
    AuditMeta,
    RepoFile,
    RepoReader,
    RepoWriter,
    TrackerAdapter,
)
from agentic_pm.engine.dependencies import DependencyGraph

if TYPE_CHECKING:
    from agentic_pm.adapters.base import PullRequest
    from agentic_pm.config.team import TeamConfig

log = logging.getLogger(__name__)

DIR = ".agent-pm/baselines"
_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")
MAX_BYTES = 1_000_000


class BaselineItem(BaseModel):
    id: str
    title: str
    due: date | None = None
    milestone: str | None = None


class Baseline(BaseModel):
    version: int = 1
    taken: date
    source: str | None = None
    reason: str = ""
    milestones: dict[str, date] = {}
    items: list[BaselineItem] = []

    @property
    def path(self) -> str:
        return f"{DIR}/{self.taken.isoformat()}.json"

    def to_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"


class Slip(BaseModel):
    milestone: str
    planned: date
    forecast: date | None  # None: everything in it is done
    days: int  # forecast minus planned (0 if done or on time)


def take(graph: DependencyGraph, today: date, source: str | None, reason: str) -> Baseline:
    """A snapshot of the open, dated work of one source (or the one tracker)."""
    tasks = [t for t in graph.tasks.values() if t.ref.source == source and t.due is not None]
    items = sorted(
        (BaselineItem(id=t.ref.id, title=t.title, due=t.due, milestone=t.milestone) for t in tasks),
        key=lambda i: (i.due or date.max, i.id),
    )
    milestones: dict[str, date] = {}
    for i in items:
        if (
            i.milestone
            and i.due
            and (i.milestone not in milestones or i.due > milestones[i.milestone])
        ):
            milestones[i.milestone] = i.due
    return Baseline(taken=today, source=source, reason=reason, milestones=milestones, items=items)


async def latest(adapter: TrackerAdapter, project: str) -> Baseline | None:
    """The newest merged baseline of a project, or None (none yet, or no repository)."""
    return await _read_one(adapter, project, newest=True)


async def first(adapter: TrackerAdapter, project: str) -> Baseline | None:
    """The oldest merged baseline: what was planned in the beginning."""
    return await _read_one(adapter, project, newest=False)


async def _read_one(adapter: TrackerAdapter, project: str, *, newest: bool) -> Baseline | None:
    if not isinstance(adapter, RepoReader):
        return None
    files = [p for p in await adapter.list_files(project, DIR) if _FILE.match(p.rsplit("/", 1)[-1])]
    for path in sorted(files, reverse=newest):
        raw = await adapter.read_file(project, path)
        if raw is None or len(raw) > MAX_BYTES:
            continue
        try:
            return Baseline.model_validate_json(raw)
        except ValidationError:
            continue  # someone broke this one by hand: fall back to the next one
    return None


def slippage(baseline: Baseline, graph: DependencyGraph, today: date) -> list[Slip]:
    """Per baselined milestone: its forecast now against the agreed date."""
    finish = graph.projected_finish(today)
    out = []
    for name, planned in sorted(baseline.milestones.items(), key=lambda m: (m[1], m[0])):
        open_finish = [
            f
            for k, t in graph.tasks.items()
            if t.milestone == name
            and t.ref.source == baseline.source
            and (f := finish.get(k) or t.due) is not None
        ]
        forecast = max(open_finish) if open_finish else None
        days = max(0, (forecast - planned).days) if forecast else 0
        out.append(Slip(milestone=name, planned=planned, forecast=forecast, days=days))
    return out


def project_of(cfg: TeamConfig, source: str | None) -> str:
    return source if cfg.multi and source else (cfg.project.repo or "")


async def agreed(cfg: TeamConfig, adapter: TrackerAdapter) -> dict[str | None, Baseline]:
    """The latest merged baseline per source (or of the one tracker)."""
    out: dict[str | None, Baseline] = {}
    keys: list[str | None] = list(cfg.sources) if cfg.multi else [None]
    for key in keys:
        project = project_of(cfg, key)
        try:
            found = await latest(adapter, project) if project else None
        except Exception:
            log.warning("reading the baseline of %s failed", key or project, exc_info=True)
            continue
        if found is not None:
            out[key] = found
    return out


async def propose(
    cfg: TeamConfig,
    adapter: TrackerAdapter,
    graph: DependencyGraph,
    source: str | None,
    today: date,
    meta: AuditMeta,
) -> PullRequest | None:
    """Open a pull request with a new baseline; None where the tracker has no repository."""
    if not isinstance(adapter, RepoWriter) or not adapter.capabilities.writes:
        return None
    project = project_of(cfg, source)
    if not project:
        return None
    baseline = take(graph, today, source, meta.reason)
    content = baseline.to_json()
    lang = cfg.ticket_language_of(source)
    t = i18n.texts("baseline", lang)
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8]
    return await adapter.open_pull_request(
        project,
        branch=f"agent-pm/baseline-{today.isoformat()}-{digest}",
        title=t["pr_title"].format(date=today.isoformat()),
        body=t["pr_body"].format(
            milestones=len(baseline.milestones),
            items=i18n.plural(lang, "work_items", len(baseline.items)),
            reason=meta.reason,
        ),
        files=[RepoFile(path=baseline.path, content=content)],
        meta=meta,
    )


def render_slips(slips: list[Slip], baseline: Baseline, lang: str) -> tuple[str, list[str]]:
    t = i18n.texts("baseline", lang)
    lines = []
    on_track = 0
    for s in slips:
        if s.forecast is None:
            lines.append(t["done"].format(milestone=s.milestone, planned=s.planned.isoformat()))
        elif s.days > 0:
            lines.append(
                t["slipped"].format(
                    milestone=s.milestone,
                    planned=s.planned.isoformat(),
                    forecast=s.forecast.isoformat(),
                    days=i18n.plural(lang, "days", s.days),
                )
            )
        else:
            on_track += 1
    if on_track:
        lines.append(t["on_track"].format(n=on_track))
    return t["heading"].format(date=baseline.taken.isoformat()), lines

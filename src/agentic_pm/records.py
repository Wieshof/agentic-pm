"""PM records in the tracker, without a database (ADR-0003).

A record is an ordinary tracker item with a type: a risk, a decision, a change
request, a plan draft, … Trackers without native types mark it with a label
(`type:risk` by default, `project.record_labels` in team.yaml to change it).
Structured fields that the tracker has no field for live in a small block in
the description that people can edit too:

    ```agent-pm
    probability: 3
    impact: 4
    review: 2026-11-20
    ```

This module reads and writes that block, lists records of a type and creates
them through adapters that can (`capabilities.creates`). It never stores
anything itself: every call reads the tracker again.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import TYPE_CHECKING

import yaml

from agentic_pm.adapters.base import (
    AuditMeta,
    CreateNotSupportedError,
    MilestoneWriter,
    NewTask,
    RecordType,
    RecordWriter,
    Task,
    TaskRef,
    TrackerAdapter,
)

if TYPE_CHECKING:
    from agentic_pm.config.team import TeamConfig

MAX_BLOCK = 4096  # ticket text is untrusted: a few lines are plenty
BLOCK = re.compile(r"```agent-pm[ \t]*\r?\n(.*?)```", re.S)
_KEY = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

Scalar = str | int | float | bool | date | None
Fields = Mapping[str, Scalar | list[str]]


# --------------------------------------------------------------------- labels


def default_label(kind: RecordType) -> str:
    return f"type:{kind.value}"


def record_labels(cfg: TeamConfig | None = None) -> dict[RecordType, str]:
    """The label for every record type: the default, or what team.yaml says."""
    custom = cfg.project.record_labels if cfg is not None else {}
    return {kind: custom.get(kind.value, default_label(kind)) for kind in RecordType}


def record_type(task: Task, cfg: TeamConfig | None = None) -> RecordType | None:
    """The record type of a task from its labels, or None for a plain work item."""
    have = {label.casefold() for label in task.labels}
    for kind, label in record_labels(cfg).items():
        if label.casefold() in have:
            return kind
    return None


# ---------------------------------------------------------------------- block


def read_block(text: str | None) -> dict[str, object]:
    """The agent-pm block of a task text as a mapping ({} if there is none or it's broken)."""
    for m in BLOCK.finditer(text or ""):
        raw = m.group(1)
        if len(raw) > MAX_BLOCK:
            continue
        try:
            # No aliases: `&a [*a, *a, …]` nests into something huge from a few bytes.
            if any(isinstance(e, yaml.AliasEvent) for e in yaml.parse(raw, Loader=yaml.SafeLoader)):
                continue
            data = yaml.safe_load(raw)
        except yaml.YAMLError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def _render_block(fields: Mapping[str, object]) -> str:
    for key in fields:
        if not _KEY.fullmatch(key):
            raise ValueError(f"agent-pm block keys are short snake_case words, not {key!r}")
    body = yaml.safe_dump(dict(fields), sort_keys=False, allow_unicode=True, width=1000)
    if "```" in body:
        raise ValueError("agent-pm block values can't contain ```")
    if len(body) > MAX_BLOCK:
        raise ValueError(f"agent-pm block is longer than {MAX_BLOCK} characters")
    return f"```agent-pm\n{body}```"


def write_block(text: str | None, fields: Fields) -> str:
    """`text` with its agent-pm block set to the existing fields updated by `fields`.

    A value of None removes that key. Everything outside the block stays as it is;
    without a block, one is added at the end.
    """
    text = text or ""
    merged: dict[str, object] = dict(read_block(text))
    for key, value in fields.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    m = BLOCK.search(text)
    if not merged:
        return (text[: m.start()] + text[m.end() :]).strip() if m else text
    block = _render_block(merged)
    if m:
        return text[: m.start()] + block + text[m.end() :]
    return f"{text.rstrip()}\n\n{block}".lstrip()


# ------------------------------------------------------------------ creating


def can_create(adapter: TrackerAdapter) -> bool:
    caps = adapter.capabilities
    return caps.creates and caps.writes and isinstance(adapter, RecordWriter)


def _writer(adapter: TrackerAdapter) -> RecordWriter:
    if not isinstance(adapter, RecordWriter) or not adapter.capabilities.creates:
        raise CreateNotSupportedError(
            f"agent-pm can't create items in {adapter.name} yet; "
            "see docs/trackers.md for the trackers that can"
        )
    if not adapter.capabilities.writes:
        raise CreateNotSupportedError(
            "writes are disabled for this project (set allow_writes: true)"
        )
    return adapter


def prepare(new: NewTask, cfg: TeamConfig | None = None, fields: Fields | None = None) -> NewTask:
    """Add the record label and the agent-pm block to a new item."""
    labels = list(new.labels)
    if new.type is not None:
        label = record_labels(cfg)[new.type]
        if label.casefold() not in (x.casefold() for x in labels):
            labels.append(label)
    description = write_block(new.description, fields) if fields else new.description
    return new.model_copy(update={"labels": labels, "description": description})


async def create_record(
    adapter: TrackerAdapter,
    project: str,
    new: NewTask,
    meta: AuditMeta,
    *,
    cfg: TeamConfig | None = None,
    fields: Fields | None = None,
) -> Task:
    """Create a task or record. Raises CreateNotSupportedError where that isn't possible."""
    return await _writer(adapter).create_task(project, prepare(new, cfg, fields), meta)


async def add_dependency(
    adapter: TrackerAdapter, blocker: TaskRef, blocked: TaskRef, meta: AuditMeta
) -> None:
    await _writer(adapter).add_dependency(blocker, blocked, meta)


async def ensure_milestone(
    adapter: TrackerAdapter,
    project: str,
    title: str,
    meta: AuditMeta,
    *,
    due: date | None = None,
    description: str = "",
    cfg: TeamConfig | None = None,
) -> str:
    """The tracker's own milestone where it has one, else a `type:milestone` item."""
    writer = _writer(adapter)
    if isinstance(writer, MilestoneWriter):
        return await writer.create_milestone(project, title, due, description, meta)
    existing = await list_records(adapter, project, RecordType.MILESTONE, cfg=cfg)
    if any(t.title.casefold() == title.casefold() for t in existing):
        return title
    new = NewTask(title=title, description=description, type=RecordType.MILESTONE, due=due)
    await writer.create_task(project, prepare(new, cfg), meta)
    return title


# ------------------------------------------------------------------- reading


async def list_records(
    adapter: TrackerAdapter,
    project: str,
    kind: RecordType,
    *,
    cfg: TeamConfig | None = None,
    include_closed: bool = False,
) -> list[Task]:
    """Every record of one type, read live from the tracker."""
    tasks = await adapter.list_tasks(project, include_closed=include_closed)
    return [t for t in tasks if record_type(t, cfg) is kind]

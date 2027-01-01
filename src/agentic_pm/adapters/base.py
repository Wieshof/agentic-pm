"""Tracker-agnostic data model and the `TrackerAdapter` protocol.

Every repository connector (GitHub, OpenProject, Plane, ...) implements
`TrackerAdapter`. The reasoning engine and the MCP server only ever talk to
this interface, never to a tracker SDK directly. See docs/architecture.md.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agentic_pm.adapters.catalog import Capabilities


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskRef(_Model):
    """Stable reference to a task in a specific tracker."""

    tracker: str = Field(description="Adapter name, e.g. 'github'")
    project: str = Field(description="Repo / project key, e.g. 'org/repo'")
    id: str = Field(description="Tracker-native task id, e.g. '142'")
    source: str | None = Field(
        default=None,
        description="Source key from team.yaml `sources:` (ADR-0006); None with one tracker",
    )

    def __str__(self) -> str:
        plain = f"{self.tracker}:{self.project}#{self.id}"
        return f"{self.source}@{plain}" if self.source else plain

    @property
    def label(self) -> str:
        """How people see it: `#142` with one tracker, `eng#142` with several."""
        return f"{self.source}#{self.id}" if self.source else f"#{self.id}"

    def bare(self) -> TaskRef:
        """The reference as the tracker itself knows it (without the source key)."""
        return self.model_copy(update={"source": None}) if self.source else self


class TaskStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    IN_REVIEW = "in_review"
    BLOCKED = "blocked"
    DONE = "done"
    CLOSED = "closed"


class Comment(_Model):
    author: str
    body: str
    created_at: datetime


class Task(_Model):
    ref: TaskRef
    title: str
    status: TaskStatus
    assignees: list[str] = []
    due: date | None = None
    estimate_hours: float | None = None
    labels: list[str] = []
    client_facing: bool = Field(
        default=False, description="Due date is committed to an external client"
    )
    url: str | None = None
    description: str | None = Field(
        default=None, description="Free text (issue body, notes column); untrusted input"
    )
    updated_at: datetime | None = Field(
        default=None, description="Last change in the tracker; used for polling trackers"
    )
    created_at: datetime | None = Field(default=None, description="When it was opened, if known")
    closed_at: datetime | None = Field(default=None, description="When it was finished, if known")
    comments: list[Comment] = []
    milestone: str | None = Field(default=None, description="Milestone / version name")
    waits_for: list[str] = Field(
        default_factory=list,
        description="Seams this task waits for, e.g. 'eng:milestone/v2.0' (ADR-0006); "
        "adapters fill it from structured fields, the agent-pm block is read on top",
    )


class EdgeKind(StrEnum):
    BLOCKS = "blocks"  # source must finish before target can start
    RELATES = "relates"
    PARENT_OF = "parent_of"


class Edge(_Model):
    source: TaskRef
    target: TaskRef
    kind: EdgeKind = EdgeKind.BLOCKS


class TaskPatch(_Model):
    """Partial update. `None` means 'leave unchanged'."""

    status: TaskStatus | None = None
    due: date | None = None
    estimate_hours: float | None = None
    assignees: list[str] | None = None
    add_labels: list[str] = []
    remove_labels: list[str] = []


class RecordType(StrEnum):
    """PM records kept in the tracker (ADR-0003); label `type:<value>` where not native."""

    MILESTONE = "milestone"
    RISK = "risk"
    ASSUMPTION = "assumption"
    ISSUE = "issue"
    DEPENDENCY = "dependency"
    CHANGE_REQUEST = "change-request"
    DECISION = "decision"
    PLAN_DRAFT = "plan-draft"
    LESSONS = "lessons"


class NewTask(_Model):
    """A task or record to create. Text fields are written as given (the caller checks them)."""

    title: str = Field(min_length=1, max_length=256)
    description: str = ""
    type: RecordType | None = Field(default=None, description="None for a plain work item")
    labels: list[str] = []
    assignees: list[str] = Field(default_factory=list, description="Tracker logins")
    due: date | None = None
    estimate_hours: float | None = Field(default=None, ge=0)
    milestone: str | None = Field(default=None, description="Existing milestone name")
    parent: TaskRef | None = None
    blocked_by: list[TaskRef] = []


class Channel(StrEnum):
    EMAIL = "email"
    WHATSAPP = "whatsapp"
    VOICE = "voice"
    CHAT = "chat"
    MATRIX = "matrix"
    SIGNAL = "signal"
    WEB = "web"
    SYSTEM = "system"


class AuditMeta(_Model):
    """Who caused a write, through which channel, and why. Rendered into the audit footer."""

    actor: str = Field(description="Person handle from team.yaml, or 'agent'")
    channel: Channel
    reason: str
    approved_by: str | None = None
    request_id: str | None = Field(
        default=None, description="Approval request this write belongs to (idempotency)"
    )
    source: str | None = Field(
        default=None,
        description="Source the write acts for (ADR-0006); must match the target's source",
    )
    item_key: str | None = Field(
        default=None,
        description="Which part of an approved plan this item is (plan drafts resume by it)",
    )


class TrackerEventKind(StrEnum):
    CREATED = "created"
    UPDATED = "updated"
    COMMENTED = "commented"
    DELETED = "deleted"
    LINKED = "linked"


class TrackerEvent(_Model):
    kind: TrackerEventKind
    ref: TaskRef
    changed_fields: list[str] = []
    at: datetime
    actor: str | None = Field(default=None, description="Tracker login that caused the event")


EventHandler = Callable[[TrackerEvent], Awaitable[None]]
Unsubscribe = Callable[[], None]


class TaskNotFoundError(LookupError):
    pass


class ReadOnlyAdapterError(PermissionError):
    """Raised by adapters that do not (yet) support writes (Phase 1 is read-only)."""


class CreateNotSupportedError(ReadOnlyAdapterError):
    """The tracker can't create items through agent-pm (yet), or writes are off."""


CLOSED_STATUSES = frozenset({TaskStatus.DONE, TaskStatus.CLOSED})


@runtime_checkable
class TrackerAdapter(Protocol):
    """Bidirectional connector to one issue tracker.

    Adapters are stateless: they fetch live data on every call and never act
    as a source of truth themselves (ADR-0001, docs/data-model.md).
    """

    name: str
    capabilities: Capabilities

    async def get_task(self, ref: TaskRef) -> Task: ...

    async def list_tasks(self, project: str, *, include_closed: bool = False) -> list[Task]:
        """All tasks of a project (open ones only unless `include_closed`)."""
        ...

    async def list_dependencies(self, ref: TaskRef) -> list[Edge]:
        """All edges where `ref` is source or target."""
        ...

    async def add_comment(self, ref: TaskRef, markdown: str, meta: AuditMeta) -> None: ...

    async def update_fields(self, ref: TaskRef, patch: TaskPatch, meta: AuditMeta) -> Task: ...

    def subscribe(self, handler: EventHandler) -> Unsubscribe: ...


@runtime_checkable
class RecordWriter(Protocol):
    """Optional: adapters that can create items (Phase 4). Check `capabilities.creates`."""

    async def create_task(self, project: str, new: NewTask, meta: AuditMeta) -> Task: ...

    async def add_dependency(self, blocker: TaskRef, blocked: TaskRef, meta: AuditMeta) -> None:
        """`blocker` must finish before `blocked` can start."""
        ...


BlockValue = str | int | float | bool | date | None | list[str]
BlockFields = Mapping[str, BlockValue]


@runtime_checkable
class BlockWriter(Protocol):
    """Optional: adapters that can update the editable agent-pm block of an item's text
    (ADR-0003), leaving everything around it as it is. A value of None removes a key."""

    async def update_block(self, ref: TaskRef, fields: BlockFields, meta: AuditMeta) -> Task: ...


@runtime_checkable
class MilestoneWriter(Protocol):
    """Optional: trackers with native milestones the agent can create (GitHub, …)."""

    async def create_milestone(
        self, project: str, title: str, due: date | None, description: str, meta: AuditMeta
    ) -> str: ...


class RepoFile(_Model):
    """A file committed via pull request (Phase 4)."""

    path: str = Field(min_length=1, max_length=500)
    content: str

    @field_validator("path")
    @classmethod
    def _safe_path(cls, v: str) -> str:
        clean = v.strip()
        if not clean or clean.startswith("/") or "\\" in clean:
            raise ValueError(f"invalid repository path: {v!r}")
        parts = clean.split("/")
        if any(p in ("", ".", "..", ".git") for p in parts):
            raise ValueError(f"unsafe repository path: {v!r}")
        return "/".join(parts)


class PullRequest(_Model):
    number: int
    url: str
    branch: str
    title: str


@runtime_checkable
class RepoReader(Protocol):
    """Optional: adapters that can read files on the repository's default branch, i.e.
    what people merged (baselines are only real once a lead merged them)."""

    async def list_files(self, project: str, directory: str) -> list[str]:
        """Paths of the files directly in `directory` ([] if there is none)."""
        ...

    async def read_file(self, project: str, path: str) -> str | None: ...


@runtime_checkable
class RepoWriter(Protocol):
    """Optional: adapters that can commit files and open a pull request (Phase 4)."""

    async def open_pull_request(
        self,
        project: str,
        *,
        branch: str,
        title: str,
        body: str,
        files: list[RepoFile],
        meta: AuditMeta,
        base: str | None = None,
    ) -> PullRequest: ...

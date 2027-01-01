"""In-memory tracker. Used for tests, demos and as the reference adapter."""

from __future__ import annotations

import os
from datetime import UTC, datetime

from agentic_pm.adapters.base import (
    CLOSED_STATUSES,
    AuditMeta,
    BlockFields,
    Comment,
    Edge,
    EdgeKind,
    EventHandler,
    NewTask,
    PullRequest,
    ReadOnlyAdapterError,
    RepoFile,
    Task,
    TaskNotFoundError,
    TaskPatch,
    TaskRef,
    TaskStatus,
    TrackerEvent,
    TrackerEventKind,
    Unsubscribe,
)
from agentic_pm.adapters.catalog import Capabilities
from agentic_pm.audit import render_audit_footer


class InMemoryTracker:
    name = "memory"
    capabilities = Capabilities(
        dependencies="native",
        estimates="native",
        due_dates="native",
        multi_assignee=True,
        hierarchy=True,
        events="webhook",
        writes=True,
        creates=True,
        records="label",
    )

    def __init__(
        self,
        tasks: list[Task] | None = None,
        edges: list[Edge] | None = None,
        signing_key: str | bytes | None = None,
    ) -> None:
        self._tasks: dict[str, Task] = {str(t.ref): t for t in tasks or []}
        self._edges: list[Edge] = list(edges or [])
        self._prs: list[tuple[PullRequest, list[RepoFile], str]] = []
        self._pr_projects: dict[int, str] = {}
        self._files: dict[str, dict[str, str]] = {}  # project → path → content (merged)
        self._handlers: list[EventHandler] = []
        self.signing_key = (
            signing_key if signing_key is not None else os.environ.get("AGENT_PM_SIGNING_KEY")
        )

    def _require(self, ref: TaskRef) -> Task:
        try:
            return self._tasks[str(ref)]
        except KeyError:
            raise TaskNotFoundError(str(ref)) from None

    async def _emit(self, kind: TrackerEventKind, ref: TaskRef, fields: list[str]) -> None:
        evt = TrackerEvent(kind=kind, ref=ref, changed_fields=fields, at=datetime.now(UTC))
        for h in list(self._handlers):
            await h(evt)

    async def get_task(self, ref: TaskRef) -> Task:
        return self._require(ref).model_copy(deep=True)

    async def list_tasks(self, project: str, *, include_closed: bool = False) -> list[Task]:
        return [
            t.model_copy(deep=True)
            for t in self._tasks.values()
            if t.ref.project == project and (include_closed or t.status not in CLOSED_STATUSES)
        ]

    async def list_dependencies(self, ref: TaskRef) -> list[Edge]:
        self._require(ref)
        return [e for e in self._edges if ref in (e.source, e.target)]

    def _check_writes(self) -> None:
        if not self.capabilities.writes:
            raise ReadOnlyAdapterError("writes are disabled for this tracker")

    async def add_comment(self, ref: TaskRef, markdown: str, meta: AuditMeta) -> None:
        self._check_writes()
        task = self._require(ref)
        body = f"{markdown}\n\n{render_audit_footer(meta, signing_key=self.signing_key)}"
        comment = Comment(author="agent-pm", body=body, created_at=datetime.now(UTC))
        self._tasks[str(ref)] = task.model_copy(update={"comments": [*task.comments, comment]})
        await self._emit(TrackerEventKind.COMMENTED, ref, ["comments"])

    async def update_block(self, ref: TaskRef, fields: BlockFields, meta: AuditMeta) -> Task:
        from agentic_pm.records import write_block

        self._check_writes()
        task = self._require(ref)
        new = task.model_copy(update={"description": write_block(task.description, fields)})
        self._tasks[str(ref)] = new
        await self._emit(TrackerEventKind.UPDATED, ref, ["description"])
        return new.model_copy(deep=True)

    async def update_fields(self, ref: TaskRef, patch: TaskPatch, meta: AuditMeta) -> Task:
        self._check_writes()
        task = self._require(ref)
        update: dict[str, object] = {}
        for field in ("status", "due", "estimate_hours", "assignees"):
            value = getattr(patch, field)
            if value is not None:
                update[field] = value
        if patch.add_labels or patch.remove_labels:
            labels = [lbl for lbl in task.labels if lbl not in patch.remove_labels]
            labels += [lbl for lbl in patch.add_labels if lbl not in labels]
            update["labels"] = labels
        new = task.model_copy(update=update)
        self._tasks[str(ref)] = new
        await self._emit(TrackerEventKind.UPDATED, ref, sorted(update))
        await self.add_comment(ref, f"Updated fields: {', '.join(sorted(update))}", meta)
        return self._tasks[str(ref)].model_copy(deep=True)

    async def create_task(self, project: str, new: NewTask, meta: AuditMeta) -> Task:
        self._check_writes()
        for other in [*new.blocked_by, *([new.parent] if new.parent else [])]:
            self._require(other)
        numbers = [int(t.ref.id) for t in self._tasks.values() if t.ref.id.isdigit()]
        ref = TaskRef(tracker=self.name, project=project, id=str(max(numbers, default=0) + 1))
        footer = render_audit_footer(meta, signing_key=self.signing_key)
        task = Task(
            ref=ref,
            title=new.title,
            status=TaskStatus.OPEN,
            assignees=list(new.assignees),
            due=new.due,
            estimate_hours=new.estimate_hours,
            labels=list(new.labels),
            milestone=new.milestone,
            description=f"{new.description}\n\n{footer}".lstrip(),
            updated_at=datetime.now(UTC),
            created_at=datetime.now(UTC),
        )
        self._tasks[str(ref)] = task
        self._edges += [Edge(source=b, target=ref) for b in new.blocked_by]
        if new.parent:
            self._edges.append(Edge(source=new.parent, target=ref, kind=EdgeKind.PARENT_OF))
        await self._emit(TrackerEventKind.CREATED, ref, ["created"])
        return task.model_copy(deep=True)

    async def add_dependency(self, blocker: TaskRef, blocked: TaskRef, meta: AuditMeta) -> None:
        self._check_writes()
        self._require(blocker)
        self._require(blocked)
        edge = Edge(source=blocker, target=blocked)
        if edge not in self._edges:
            self._edges.append(edge)
            await self._emit(TrackerEventKind.LINKED, blocked, ["dependencies"])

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
    ) -> PullRequest:
        self._check_writes()
        if not files:
            raise ValueError("open_pull_request requires at least one file")
        num = len(self._prs) + 1
        footer = render_audit_footer(meta, signing_key=self.signing_key)
        pr = PullRequest(
            number=num,
            url=f"memory://{project}/pull/{num}",
            branch=branch,
            title=title,
        )
        self._prs.append((pr, list(files), f"{body}\n\n{footer}".lstrip()))
        self._pr_projects[num] = project
        return pr

    def merge_pull_request(self, number: int) -> None:
        """Tests: what a person merging the pull request does."""
        _, files, _ = self._prs[number - 1]
        repo = self._files.setdefault(self._pr_projects[number], {})
        for f in files:
            repo[f.path] = f.content

    async def list_files(self, project: str, directory: str) -> list[str]:
        prefix = directory.strip("/") + "/"
        return sorted(
            p
            for p in self._files.get(project, {})
            if p.startswith(prefix) and "/" not in p[len(prefix) :]
        )

    async def read_file(self, project: str, path: str) -> str | None:
        return self._files.get(project, {}).get(path)

    def subscribe(self, handler: EventHandler) -> Unsubscribe:
        self._handlers.append(handler)
        return lambda: self._handlers.remove(handler)

"""GitHub Issues adapter (read-only, Phase 1).

Maps GitHub issues to the tracker-agnostic `Task` model:

| Task field      | Source                                                          |
|-----------------|-----------------------------------------------------------------|
| status          | closed -> done / closed (not planned); open + `status:*` label  |
| due             | `Due: YYYY-MM-DD` line in body, else milestone due date         |
| estimate_hours  | `Estimate: 4h/2d/1w` line in body, or `estimate:4h` label       |
| client_facing   | `client-facing` label                                           |
| dependencies    | native blocked-by / blocking, sub-issues, `Blocked by #N` lines |

Webhooks: pass deliveries to `handle_webhook()`; verify them first with
`verify_signature()`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote

import httpx

from agentic_pm.adapters._text import (
    format_hours,
    parse_due,
    parse_estimate,
    parse_issue_links,
    set_body_field,
)
from agentic_pm.adapters.base import (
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
from agentic_pm.adapters.catalog import load_catalog
from agentic_pm.audit import render_audit_footer
from agentic_pm.ingress import Decision, WebhookGate

_STATUS_LABELS: dict[str, TaskStatus] = {
    "status:blocked": TaskStatus.BLOCKED,
    "blocked": TaskStatus.BLOCKED,
    "status:in-review": TaskStatus.IN_REVIEW,
    "in review": TaskStatus.IN_REVIEW,
    "status:in-progress": TaskStatus.IN_PROGRESS,
    "in progress": TaskStatus.IN_PROGRESS,
}
_NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="next"')
_REPO_FROM_URL = re.compile(r"/repos/([^/]+/[^/]+)$")
_SAFE_PART = re.compile(r"[A-Za-z0-9_.-]+")
_SAFE_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


class GitHubError(RuntimeError):
    pass


class InvalidReferenceError(TaskNotFoundError, ValueError):
    """A reference that can't name a GitHub issue; no request is sent."""


def verify_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Check the `X-Hub-Signature-256` header of a webhook delivery."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", signature_header)


class GitHubAdapter:
    name = "github"

    def __init__(
        self,
        token: str | None,
        api_url: str = "https://api.github.com",
        transport: httpx.AsyncBaseTransport | None = None,
        gate: WebhookGate | None = None,
        allow_writes: bool = False,
        signing_key: str | bytes | None = None,
        project: str | None = None,
        max_pages: int = 1000,
    ) -> None:
        if project is not None:
            self._project_path(project)
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        self.project = project  # webhooks are only accepted for this repository
        self.max_pages = max_pages
        # Writes are opt-in per project (`project.allow_writes`); Phase 1 behaviour otherwise.
        self.capabilities = load_catalog()["github"].capabilities(writes=allow_writes)
        self.signing_key = (
            signing_key
            if signing_key is not None
            else (gate.signing_key if gate is not None else os.environ.get("AGENT_PM_SIGNING_KEY"))
        )
        # Self-trigger protection + de-duplication for incoming webhooks.
        self.gate = gate or WebhookGate(signing_key=self.signing_key)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agentic-pm",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=api_url.rstrip("/"), headers=headers, timeout=30.0, transport=transport
        )
        self._origin = httpx.URL(api_url)
        self._handlers: list[EventHandler] = []
        self.last_decision: Decision | None = None

    # ---------------------------------------------------------------- HTTP

    async def _get(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        try:
            resp = await self._client.get(url, params=params)
        except httpx.HTTPError as e:
            raise GitHubError(f"GitHub request failed: {e}") from e
        if resp.status_code == 404:
            raise TaskNotFoundError(url)
        if resp.status_code >= 400:
            raise GitHubError(f"GitHub {resp.status_code} for {url}: {resp.text[:200]}")
        return resp

    async def _send(self, method: str, url: str, payload: dict[str, Any]) -> httpx.Response:
        if not self.capabilities.writes:
            raise ReadOnlyAdapterError(
                "writes are disabled for this project (set project.allow_writes: true)"
            )
        try:
            resp = await self._client.request(method, url, json=payload)
        except httpx.HTTPError as e:
            raise GitHubError(f"GitHub request failed: {e}") from e
        if resp.status_code == 404:
            raise TaskNotFoundError(url)
        if resp.status_code >= 400:
            raise GitHubError(f"GitHub {resp.status_code} for {url}: {resp.text[:200]}")
        return resp

    async def _get_all(self, url: str, params: dict[str, Any] | None = None) -> list[Any]:
        items: list[Any] = []
        next_url: str | None = url
        first = True
        for _ in range(self.max_pages):
            resp = await self._get(next_url or url, params if first else None)
            first = False
            items.extend(resp.json())
            m = _NEXT_LINK.search(resp.headers.get("link", ""))
            if not m:
                return items
            nxt = httpx.URL(m.group(1))
            # The token goes with every request: only ever follow links to the same API.
            if (nxt.scheme, nxt.host, nxt.port) != (
                self._origin.scheme,
                self._origin.host,
                self._origin.port,
            ):
                raise GitHubError(f"GitHub pagination link leaves {self._origin.host}; refused")
            next_url = m.group(1)
        raise GitHubError(f"GitHub pagination exceeded {self.max_pages} pages for {url}")

    # ------------------------------------------------------------- mapping

    @staticmethod
    def _project_path(project: str) -> str:
        parts = project.split("/")
        if len(parts) != 2 or any(
            not _SAFE_PART.fullmatch(part) or part in (".", "..") for part in parts
        ):
            raise InvalidReferenceError("GitHub project must be owner/repository")
        return project

    @classmethod
    def _issue_path(cls, ref: TaskRef) -> str:
        project = cls._project_path(ref.project)
        if not re.fullmatch(r"[0-9]+", ref.id) or int(ref.id) < 1:
            raise InvalidReferenceError("GitHub issue number must be a positive integer")
        return f"/repos/{project}/issues/{ref.id}"

    def _ref(self, project: str, number: int | str) -> TaskRef:
        return TaskRef(tracker=self.name, project=project, id=str(number))

    @staticmethod
    def _project_of(issue: dict[str, Any], default: str) -> str:
        m = _REPO_FROM_URL.search(issue.get("repository_url", ""))
        return m.group(1) if m else default

    def _to_task(self, project: str, issue: dict[str, Any], comments: list[Any]) -> Task:
        labels = [lbl["name"] if isinstance(lbl, dict) else str(lbl) for lbl in issue["labels"]]
        body = issue.get("body") or ""
        if issue["state"] == "closed":
            status = (
                TaskStatus.CLOSED if issue.get("state_reason") == "not_planned" else TaskStatus.DONE
            )
        else:
            status = next(
                (s for lbl in labels if (s := _STATUS_LABELS.get(lbl.lower()))), TaskStatus.OPEN
            )
        due = parse_due(body)
        milestone = issue.get("milestone") or {}
        if due is None and milestone.get("due_on"):
            due = datetime.fromisoformat(milestone["due_on"].replace("Z", "+00:00")).date()
        return Task(
            ref=self._ref(project, issue["number"]),
            title=issue["title"],
            status=status,
            assignees=[a["login"] for a in issue.get("assignees") or []],
            due=due,
            estimate_hours=parse_estimate(body, labels),
            labels=labels,
            milestone=milestone.get("title") or None,
            client_facing="client-facing" in (lbl.lower() for lbl in labels),
            url=issue.get("html_url"),
            description=body or None,
            updated_at=_ts(issue.get("updated_at")),
            created_at=_ts(issue.get("created_at")),
            closed_at=_ts(issue.get("closed_at")),
            comments=[
                Comment(
                    author=(c.get("user") or {}).get("login", "ghost"),
                    body=c.get("body") or "",
                    created_at=datetime.fromisoformat(c["created_at"].replace("Z", "+00:00")),
                )
                for c in comments
            ],
        )

    # ------------------------------------------------------------ protocol

    async def get_task(self, ref: TaskRef) -> Task:
        base = self._issue_path(ref)
        issue = (await self._get(base)).json()
        comments = await self._get_all(f"{base}/comments") if issue.get("comments") else []
        return self._to_task(ref.project, issue, comments)

    async def list_tasks(self, project: str, *, include_closed: bool = False) -> list[Task]:
        issues = await self._get_all(
            f"/repos/{self._project_path(project)}/issues",
            {"state": "all" if include_closed else "open", "per_page": 100},
        )
        return [self._to_task(project, i, []) for i in issues if "pull_request" not in i]

    async def list_dependencies(self, ref: TaskRef) -> list[Edge]:
        base = self._issue_path(ref)
        issue = (await self._get(base)).json()
        edges: list[Edge] = []
        deps = issue.get("issue_dependencies_summary") or {}
        if deps.get("total_blocked_by", deps.get("blocked_by", 0)):
            for other in await self._get_all(f"{base}/dependencies/blocked_by"):
                src = self._ref(self._project_of(other, ref.project), other["number"])
                edges.append(Edge(source=src, target=ref))
        if deps.get("total_blocking", deps.get("blocking", 0)):
            for other in await self._get_all(f"{base}/dependencies/blocking"):
                tgt = self._ref(self._project_of(other, ref.project), other["number"])
                edges.append(Edge(source=ref, target=tgt))
        if (issue.get("sub_issues_summary") or {}).get("total"):
            for child in await self._get_all(f"{base}/sub_issues"):
                tgt = self._ref(self._project_of(child, ref.project), child["number"])
                edges.append(Edge(source=ref, target=tgt, kind=EdgeKind.PARENT_OF))
        blocked_by, blocks = parse_issue_links(issue.get("body"))
        edges += [Edge(source=self._ref(ref.project, n), target=ref) for n in blocked_by]
        edges += [Edge(source=ref, target=self._ref(ref.project, n)) for n in blocks]
        unique: dict[tuple[str, str, str], Edge] = {}
        for e in edges:
            unique.setdefault((str(e.source), str(e.target), e.kind), e)
        return list(unique.values())

    async def add_comment(self, ref: TaskRef, markdown: str, meta: AuditMeta) -> None:
        body = f"{markdown}\n\n{render_audit_footer(meta, signing_key=self.signing_key)}"
        await self._send("POST", f"{self._issue_path(ref)}/comments", {"body": body})

    async def update_block(self, ref: TaskRef, fields: BlockFields, meta: AuditMeta) -> Task:
        """Rewrite only the agent-pm block of the issue body (one PATCH, no comment:
        it's the agent's own bookkeeping, visible in the issue's edit history)."""
        from agentic_pm.records import write_block

        if not self.capabilities.writes:
            raise ReadOnlyAdapterError(
                "writes are disabled for this project (set project.allow_writes: true)"
            )
        base = self._issue_path(ref)
        issue = (await self._get(base)).json()
        body = write_block(issue.get("body") or "", fields)
        if body != (issue.get("body") or ""):
            await self._send("PATCH", base, {"body": body})
            issue["body"] = body
        return self._to_task(ref.project, issue, [])

    async def update_fields(self, ref: TaskRef, patch: TaskPatch, meta: AuditMeta) -> Task:
        """Apply a patch in one PATCH request, then leave an audited comment.

        Status `done`/`closed` close the issue; other statuses reopen it and set a
        `status:*` label. Due date and estimate are kept as `Due:` / `Estimate:`
        lines in the body (GitHub has no native fields for them).
        """
        if not self.capabilities.writes:
            raise ReadOnlyAdapterError(
                "writes are disabled for this project (set project.allow_writes: true)"
            )
        base = self._issue_path(ref)
        issue = (await self._get(base)).json()
        before = self._to_task(ref.project, issue, [])
        labels = [lbl["name"] if isinstance(lbl, dict) else str(lbl) for lbl in issue["labels"]]
        body = issue.get("body") or ""
        payload: dict[str, Any] = {}
        changes: list[str] = []

        if patch.status is not None and patch.status != before.status:
            labels = [lbl for lbl in labels if lbl.lower() not in _STATUS_LABELS]
            if patch.status in (TaskStatus.DONE, TaskStatus.CLOSED):
                payload["state"] = "closed"
                payload["state_reason"] = (
                    "completed" if patch.status is TaskStatus.DONE else "not_planned"
                )
            else:
                payload["state"] = "open"
                if patch.status is not TaskStatus.OPEN:
                    labels.append(f"status:{patch.status.value.replace('_', '-')}")
            payload["labels"] = labels
            changes.append(f"status {before.status.value} → {patch.status.value}")
        if patch.add_labels or patch.remove_labels:
            labels = [lbl for lbl in labels if lbl not in patch.remove_labels]
            labels += [lbl for lbl in patch.add_labels if lbl not in labels]
            payload["labels"] = labels
            if patch.add_labels:
                changes.append("labels +" + ", +".join(patch.add_labels))
            if patch.remove_labels:
                changes.append("labels -" + ", -".join(patch.remove_labels))
        if patch.assignees is not None and sorted(patch.assignees) != sorted(before.assignees):
            payload["assignees"] = patch.assignees
            changes.append(
                f"assignees {', '.join(before.assignees) or '-'} → {', '.join(patch.assignees)}"
            )
        if patch.due is not None and patch.due != before.due:
            body = set_body_field(body, "Due", patch.due.isoformat())
            payload["body"] = body
            changes.append(f"due {before.due or '-'} → {patch.due}")
        if patch.estimate_hours is not None and patch.estimate_hours != before.estimate_hours:
            body = set_body_field(body, "Estimate", format_hours(patch.estimate_hours))
            payload["body"] = body
            changes.append(f"estimate → {format_hours(patch.estimate_hours)}")

        if payload:
            await self._send("PATCH", base, payload)
            summary = "Updated by agent-pm: " + "; ".join(changes) + f".\n\n_{meta.reason}_"
            await self.add_comment(ref, summary, meta)
        return await self.get_task(ref)

    # -------------------------------------------------------------- creating

    async def _milestone_number(self, project: str, title: str) -> int | None:
        path = f"/repos/{self._project_path(project)}/milestones"
        for m in await self._get_all(path, {"state": "all", "per_page": 100}):
            if str(m.get("title", "")).casefold() == title.casefold():
                return int(m["number"])
        return None

    async def create_task(self, project: str, new: NewTask, meta: AuditMeta) -> Task:
        """One issue, then its links. The audit footer goes into the issue body."""
        path = f"/repos/{self._project_path(project)}/issues"
        for other in [*new.blocked_by, *([new.parent] if new.parent else [])]:
            self._issue_path(other)  # refuse bad references before anything is created
        body = new.description
        if new.due is not None:
            body = set_body_field(body, "Due", new.due.isoformat())
        if new.estimate_hours is not None:
            body = set_body_field(body, "Estimate", format_hours(new.estimate_hours))
        footer = render_audit_footer(meta, signing_key=self.signing_key)
        payload: dict[str, Any] = {"title": new.title, "body": f"{body}\n\n{footer}".lstrip()}
        if new.labels:
            payload["labels"] = list(dict.fromkeys(new.labels))
        if new.assignees:
            payload["assignees"] = new.assignees
        if new.milestone:
            number = await self._milestone_number(project, new.milestone)
            if number is None:
                raise GitHubError(f"GitHub milestone '{new.milestone}' doesn't exist in {project}")
            payload["milestone"] = number
        created = (await self._send("POST", path, payload)).json()
        ref = self._ref(project, created["number"])
        for blocker in new.blocked_by:
            await self._link(blocker, ref, created.get("body") or "")
        if new.parent is not None:
            await self._send(
                "POST",
                f"{self._issue_path(new.parent)}/sub_issues",
                {"sub_issue_id": created["id"]},
            )
        return self._to_task(project, created, [])

    async def _link(self, blocker: TaskRef, blocked: TaskRef, body: str | None = None) -> str:
        """Native blocked-by link; where the API isn't there (older GitHub Enterprise),
        a `Blocked by #N` line in the body, which is read the same way."""
        other = (await self._get(self._issue_path(blocker))).json()
        base = self._issue_path(blocked)
        try:
            await self._send("POST", f"{base}/dependencies/blocked_by", {"issue_id": other["id"]})
            return "native"
        except (TaskNotFoundError, GitHubError):
            if blocker.project.casefold() != blocked.project.casefold():
                raise
        if body is None:
            body = (await self._get(base)).json().get("body") or ""
        await self._send("PATCH", base, {"body": f"Blocked by #{blocker.id}\n\n{body}"})
        return "body"

    async def add_dependency(self, blocker: TaskRef, blocked: TaskRef, meta: AuditMeta) -> None:
        how = await self._link(blocker, blocked)
        same = blocker.project.casefold() == blocked.project.casefold()
        where = f"#{blocker.id}" if same else f"{blocker.project}#{blocker.id}"
        await self.add_comment(
            blocked,
            f"Linked by agent-pm: blocked by {where}"
            + (" (as a line in the description)" if how == "body" else "")
            + f".\n\n_{meta.reason}_",
            meta,
        )

    async def create_milestone(
        self, project: str, title: str, due: date | None, description: str, meta: AuditMeta
    ) -> str:
        """A native milestone (idempotent by title). Returns its title."""
        if await self._milestone_number(project, title) is not None:
            return title
        footer = render_audit_footer(meta, signing_key=self.signing_key)
        payload: dict[str, Any] = {
            "title": title,
            "description": f"{description}\n\n{footer}".lstrip(),
        }
        if due is not None:
            payload["due_on"] = f"{due.isoformat()}T23:59:59Z"
        created = (
            await self._send("POST", f"/repos/{self._project_path(project)}/milestones", payload)
        ).json()
        return str(created.get("title") or title)

    @staticmethod
    def _branch_name(branch: str) -> str:
        clean = branch.strip()
        if (
            not _SAFE_BRANCH.fullmatch(clean)
            or ".." in clean
            or "//" in clean
            or clean.endswith(("/", ".lock", "."))
        ):
            raise InvalidReferenceError(f"invalid branch name: {branch!r}")
        return clean

    async def list_files(self, project: str, directory: str) -> list[str]:
        repo = self._project_path(project)
        path = quote(directory.strip("/"), safe="/")
        try:
            data = (await self._get(f"/repos/{repo}/contents/{path}")).json()
        except TaskNotFoundError:
            return []
        if not isinstance(data, list):
            return []
        return sorted(str(e["path"]) for e in data if e.get("type") == "file")

    async def read_file(self, project: str, path: str) -> str | None:
        repo = self._project_path(project)
        try:
            data = (
                await self._get(f"/repos/{repo}/contents/{quote(path.strip('/'), safe='/')}")
            ).json()
        except TaskNotFoundError:
            return None
        if not isinstance(data, dict) or data.get("encoding") != "base64":
            return None
        return base64.b64decode(str(data.get("content") or "")).decode("utf-8")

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
        """Create a branch, commit `files` in one tree commit, and open a pull request."""
        if not self.capabilities.writes:
            raise ReadOnlyAdapterError(
                "writes are disabled for this project (set project.allow_writes: true)"
            )
        if not files:
            raise ValueError("open_pull_request requires at least one file")
        repo = self._project_path(project)
        head = self._branch_name(branch)
        base_branch = (
            self._branch_name(base)
            if base
            else str((await self._get(f"/repos/{repo}")).json()["default_branch"])
        )
        ref_data = (
            await self._get(f"/repos/{repo}/git/ref/heads/{quote(base_branch, safe='/')}")
        ).json()
        base_sha = str(ref_data["object"]["sha"])
        commit_data = (await self._get(f"/repos/{repo}/git/commits/{base_sha}")).json()
        base_tree = str(commit_data["tree"]["sha"])
        tree_resp = (
            await self._send(
                "POST",
                f"/repos/{repo}/git/trees",
                {
                    "base_tree": base_tree,
                    "tree": [
                        {"path": f.path, "mode": "100644", "type": "blob", "content": f.content}
                        for f in files
                    ],
                },
            )
        ).json()
        footer = render_audit_footer(meta, signing_key=self.signing_key)
        commit_msg = f"{title}\n\n{meta.reason}\n\n{footer}".strip()
        new_commit = (
            await self._send(
                "POST",
                f"/repos/{repo}/git/commits",
                {
                    "message": commit_msg,
                    "tree": str(tree_resp["sha"]),
                    "parents": [base_sha],
                },
            )
        ).json()
        await self._send(
            "POST",
            f"/repos/{repo}/git/refs",
            {"ref": f"refs/heads/{head}", "sha": str(new_commit["sha"])},
        )
        pr = (
            await self._send(
                "POST",
                f"/repos/{repo}/pulls",
                {
                    "title": title,
                    "head": head,
                    "base": base_branch,
                    "body": f"{body}\n\n{footer}".lstrip(),
                },
            )
        ).json()
        return PullRequest(
            number=int(pr["number"]),
            url=str(pr.get("html_url") or ""),
            branch=head,
            title=str(pr.get("title") or title),
        )

    def subscribe(self, handler: EventHandler) -> Unsubscribe:
        self._handlers.append(handler)
        return lambda: self._handlers.remove(handler)

    # ------------------------------------------------------------- webhooks

    async def handle_webhook(
        self, event: str, payload: dict[str, Any], delivery_id: str | None = None
    ) -> TrackerEvent | None:
        """Translate a GitHub webhook delivery into a `TrackerEvent` and notify subscribers.

        `delivery_id` is the `X-GitHub-Delivery` header. Returns None when the
        delivery is ignored: not an issue event, a duplicate, the agent's own
        change, or part of a burst (see `agentic_pm.ingress`). The reason is
        kept in `self.last_decision`.
        """
        issue = payload.get("issue")
        repo = (payload.get("repository") or {}).get("full_name")
        if not issue or not repo or "pull_request" in issue:
            return None
        if self.project is None or repo.casefold() != self.project.casefold():
            return None  # a shared secret must not let another repository in
        action = payload.get("action", "")
        if event == "issues":
            kind = {
                "opened": TrackerEventKind.CREATED,
                "deleted": TrackerEventKind.DELETED,
            }.get(action, TrackerEventKind.UPDATED)
            changed = sorted((payload.get("changes") or {}).keys()) or [action]
        elif event == "issue_comment":
            kind, changed = TrackerEventKind.COMMENTED, ["comments"]
        elif event in ("issue_dependencies", "sub_issues"):
            kind, changed = TrackerEventKind.LINKED, [event]
        else:
            return None
        ref = self._ref(repo, issue["number"])
        actor = (payload.get("sender") or {}).get("login")
        text = (payload.get("comment") or {}).get("body") if event == "issue_comment" else None
        if event == "issues" and action == "opened":
            text = issue.get("body")  # an issue the agent created carries its footer
        self.last_decision = self.gate.admit(
            ticket=str(ref), kind=kind, delivery_id=delivery_id, actor=actor, text=text
        )
        if not self.last_decision.admitted:
            return None
        evt = TrackerEvent(
            kind=kind,
            ref=ref,
            changed_fields=changed,
            at=datetime.now(UTC),
            actor=actor,
        )
        for h in list(self._handlers):
            await h(evt)
        return evt

    async def aclose(self) -> None:
        await self._client.aclose()


__all__ = ["GitHubAdapter", "GitHubError", "verify_signature"]

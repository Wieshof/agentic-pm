"""Permission & Audit Guard: the only way the agent changes a tracker.

* Low-risk writes run right away, with the audit footer.
* Medium/high-risk changes become signed approval requests (see approvals.py):
  the task owner (medium) or the leads (high) get a friendly message with a
  link to the control plane; a short "waiting for OK" comment goes on the ticket.
* Approving re-checks the live task, so stale or repeated approvals never
  apply anything blindly.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, date, datetime

from pydantic import BaseModel

from agentic_pm import i18n, records
from agentic_pm.adapters.base import (
    CLOSED_STATUSES,
    AuditMeta,
    BlockWriter,
    CreateNotSupportedError,
    NewTask,
    ReadOnlyAdapterError,
    RecordType,
    Task,
    TaskNotFoundError,
    TaskPatch,
    TaskRef,
    TaskStatus,
    TrackerAdapter,
)
from agentic_pm.approvals import (
    DEFAULT_TTL,
    ActionApproval,
    ApprovalRequest,
    PlanApproval,
    Signer,
    snapshot,
)
from agentic_pm.audit import (
    RiskTier,
    audit_meta_in,
    classify_new,
    classify_patch,
    configure_signing_key,
    is_allowed,
)
from agentic_pm.config.team import TeamConfig
from agentic_pm.knowledge import inert
from agentic_pm.messages import describe_patch, render
from agentic_pm.notify import Notifier
from agentic_pm.plans import Plan, draft_problem, item_description, read_draft, render_draft

log = logging.getLogger(__name__)

# Records that carry a plan and are approved with one link, and their text area.
PLAN_KINDS: dict[RecordType, str] = {
    RecordType.PLAN_DRAFT: "plan",
    RecordType.CHANGE_REQUEST: "change",
}


class Outcome(BaseModel):
    applied: bool
    tier: RiskTier
    # applied | pending | stale | declined | already_declined | already_applied
    # plan drafts also: changed (fresh request sent) | unreadable
    status: str
    task: Task | None = None
    waiting_for: list[str] = []
    message: str = ""
    created: list[TaskRef] = []


class StaleApproval(RuntimeError):
    pass


class ApprovalRequired(PermissionError):
    """Creating this (a work item, a milestone) needs a lead's approval first."""


class Guard:
    def __init__(
        self,
        cfg: TeamConfig,
        adapter: TrackerAdapter,
        notifier: Notifier,
        signer: Signer | None = None,
        ttl: int = DEFAULT_TTL,
    ) -> None:
        self.cfg = cfg
        self.adapter = adapter
        self.notifier = notifier
        self.signer = signer
        self.ttl = ttl
        if signer is not None:  # footers are written and read with the approvals key
            configure_signing_key(signer.key)

    # ---------------------------------------------------------------- helpers

    def _approvers(self, task: Task, tier: RiskTier) -> list[str]:
        source = task.ref.source
        leads = self.cfg.leads_of(source)
        if tier is RiskTier.HIGH:
            return leads
        owners = [h for login in task.assignees if (h := self.cfg.handle_for_login(login, source))]
        return owners or leads

    def approval_url(self, token: str) -> str:
        base = (self.cfg.project.control_plane_url or "http://localhost:8787").rstrip("/")
        return f"{base}/approve?t={token}"

    def _names(self, handles: list[str]) -> str:
        return ", ".join(self.cfg.display_name(h) for h in handles)

    # ----------------------------------------------------------------- writes

    def _require_writes(self) -> None:
        if not self.adapter.capabilities.writes:
            raise ReadOnlyAdapterError(
                "writes are disabled for this project (set project.allow_writes: true)"
            )

    async def comment(self, ref: TaskRef, markdown: str, meta: AuditMeta) -> None:
        """Low-risk: always allowed (if the project allows writes), always audited."""
        self._require_writes()
        await self.adapter.add_comment(ref, markdown, meta)

    async def create(
        self,
        project: str,
        new: NewTask,
        meta: AuditMeta,
        *,
        fields: records.Fields | None = None,
    ) -> Task:
        """Create a record or task. Records (risk, decision, …) are low-risk and audited.
        Work items and milestones run only as part of something a lead approved
        (`meta.approved_by`), e.g. a plan draft."""
        self._require_writes()
        lead_approved = meta.approved_by in self.cfg.leads_of(meta.source)
        if not is_allowed(classify_new(new), meta) and not lead_approved:
            raise ApprovalRequired(
                f"creating '{new.title}' needs a lead's approval (draft it first)"
            )
        return await records.create_record(
            self.adapter, project, new, meta, cfg=self.cfg, fields=fields
        )

    async def milestone(
        self,
        project: str,
        title: str,
        meta: AuditMeta,
        *,
        due: date | None = None,
        description: str = "",
    ) -> str:
        """A milestone changes the plan: only as part of something a lead approved."""
        self._require_writes()
        if meta.approved_by not in self.cfg.leads_of(meta.source):
            raise ApprovalRequired(f"creating milestone '{title}' needs a lead's approval")
        return await records.ensure_milestone(
            self.adapter, project, title, meta, due=due, description=description, cfg=self.cfg
        )

    async def update_block(self, ref: TaskRef, fields: records.Fields, meta: AuditMeta) -> Task:
        """Low-risk: update the agent-pm block of a record (RAID scores, dates). Only
        records: a work item's text is its owner's, not the agent's bookkeeping."""
        self._require_writes()
        if not isinstance(self.adapter, BlockWriter):
            raise CreateNotSupportedError("this tracker can't update item text yet")
        task = await self.adapter.get_task(ref)
        if records.record_type(task, self.cfg) is None:
            raise ValueError(f"{ref.label} is not a record")
        return await self.adapter.update_block(ref, fields, meta)

    async def link(self, blocker: TaskRef, blocked: TaskRef, meta: AuditMeta) -> None:
        """Low-risk: `blocker` must finish before `blocked` can start. Audited."""
        self._require_writes()
        await records.add_dependency(self.adapter, blocker, blocked, meta)

    async def propose(
        self, ref: TaskRef, patch: TaskPatch, meta: AuditMeta, *, owner_confirmed: bool = False
    ) -> Outcome:
        self._require_writes()
        task = await self.adapter.get_task(ref)
        tier = classify_patch(task, patch)
        confirmed = False
        if owner_confirmed:
            approvers = self._approvers(task, RiskTier.MEDIUM)
            if meta.actor in approvers:
                confirmed = True
        if is_allowed(tier, meta, owner_confirmed=confirmed):
            updated = await self.adapter.update_fields(ref, patch, meta)
            return Outcome(applied=True, tier=tier, status="applied", task=updated)
        if self.signer is None:
            raise RuntimeError("approvals need AGENT_PM_SIGNING_KEY")

        approvers = self._approvers(task, tier)
        exp = self.signer.now() + self.ttl
        before = snapshot(task, patch)
        request = None
        for handle in approvers:
            request = ApprovalRequest(
                ref=ref,
                patch=patch,
                before=before,
                tier=tier.value,
                reason=meta.reason,
                actor=meta.actor,
                channel=meta.channel,
                approver=handle,
                exp=exp,
            )
            lang = self.cfg.language_of(handle)
            change, short = describe_patch(task, patch, lang)
            await self.notifier.notify(
                handle,
                render(lang, "approval_subject", change_short=short, id=ref.id, title=task.title),
                render(
                    lang,
                    "approval_body",
                    name=self.cfg.display_name(handle),
                    actor=self.cfg.display_name(meta.actor)
                    if meta.actor in self.cfg.people
                    else meta.actor,
                    change=change,
                    id=ref.id,
                    title=task.title,
                    reason=meta.reason,
                    why_tier=render(lang, f"why_{tier.value}"),
                    url=self.approval_url(self.signer.sign(request)),
                    expires=datetime.fromtimestamp(exp, UTC).strftime("%Y-%m-%d %H:%M UTC"),
                ),
                ref=ref,
            )
        if self.adapter.capabilities.writes and request is not None:
            lang = self.cfg.ticket_language_of(ref.source)
            change, _ = describe_patch(task, patch, lang)
            await self.adapter.add_comment(
                ref,
                render(lang, "pending_comment", change=change, names=self._names(approvers)),
                meta.model_copy(update={"request_id": request.request_id}),
            )
        return Outcome(applied=False, tier=tier, status="pending", task=task, waiting_for=approvers)

    async def decide(self, token: str, approve: bool) -> Outcome:
        """Apply (or decline) a signed request after re-checking the live task."""
        if self.signer is None:
            raise RuntimeError("approvals need AGENT_PM_SIGNING_KEY")
        req = self.signer.verify(token)
        task = await self.adapter.get_task(req.ref)
        tier = RiskTier(req.tier)
        lang = self.cfg.ticket_language_of(req.ref.source)
        name = self.cfg.display_name(req.approver)
        reason = req.reason
        if approve:
            reason = f"{req.reason} ({render(lang, 'approved_comment', name=name)})"
        meta = AuditMeta(
            actor=req.actor,
            channel=req.channel,
            reason=reason,
            approved_by=req.approver if approve else None,
            request_id=req.request_id,
            source=req.ref.source,
        )
        # Someone no longer on the team, or no longer this task's owner, can't decide.
        if req.approver not in self.cfg.people or req.approver not in self._approvers(task, tier):
            return Outcome(
                applied=False,
                tier=tier,
                status="stale",
                task=task,
                message="You are no longer an approver for this change.",
            )
        # One "no" ends the request for everyone, and one "yes" is used up: a link must
        # not bring a request back, even if the task was changed back meanwhile. Both
        # are read from the ticket (only footers signed with our key count).
        for c in task.comments:
            m = audit_meta_in(c.body, self.signer.key)
            if m is None or m.request_id != req.request_id:
                continue
            if "🙅" in c.body:
                return Outcome(applied=False, tier=tier, status="already_declined", task=task)
            if m.approved_by:
                return Outcome(applied=False, tier=tier, status="already_applied", task=task)
        if not approve:
            change, _ = describe_patch(task, req.patch, lang)
            if self.adapter.capabilities.writes:
                await self.adapter.add_comment(
                    req.ref, render(lang, "declined_comment", name=name, change=change), meta
                )
            return Outcome(applied=False, tier=tier, status="declined", task=task)
        if snapshot(task, req.patch) != req.before:
            return Outcome(
                applied=False,
                tier=tier,
                status="stale",
                task=task,
                message="The task changed since this was proposed (or it was already applied).",
            )
        updated = await self.adapter.update_fields(req.ref, req.patch, meta)
        return Outcome(applied=True, tier=tier, status="applied", task=updated)

    async def _created_for(self, project: str, request_id: str) -> dict[str, Task]:
        """Items already created for an approval, by item key (read from their footers)."""
        assert self.signer is not None
        found: dict[str, Task] = {}
        for task in await self.adapter.list_tasks(project, include_closed=True):
            # The footer is in the description (GitHub) or in the first note (spreadsheets).
            for text in [task.description, *(c.body for c in task.comments)]:
                m = audit_meta_in(text, self.signer.key)
                if m is not None and m.request_id == request_id and m.item_key:
                    found[m.item_key] = task
                    break
        return found

    # ----------------------------------------------------------- action items

    async def propose_action(
        self, title: str, owner: str, meta: AuditMeta, *, due: date | None, about: str | None
    ) -> Outcome:
        """Ask `owner` to take on an action item from meeting notes. Nothing is written:
        the task exists once they say yes, and it can only ever be theirs."""
        self._require_writes()
        if not records.can_create(self.adapter):
            raise CreateNotSupportedError("this tracker can't create items through agent-pm yet")
        if self.signer is None:
            raise RuntimeError("approvals need AGENT_PM_SIGNING_KEY")
        if owner not in self.cfg.people or not self.cfg.belongs(owner, meta.source):
            raise ValueError(f"{owner} isn't part of this project")
        exp = self.signer.now() + self.ttl
        request = ActionApproval(
            title=" ".join(inert(title).split())[:200],
            due=due,
            source=meta.source,
            about=about,
            reason=meta.reason,
            actor=meta.actor,
            channel=meta.channel,
            approver=owner,
            exp=exp,
        )
        lang = self.cfg.language_of(owner)
        t = i18n.texts("meeting", lang)
        await self.notifier.notify(
            owner,
            t["action_subject"].format(title=request.title),
            t["action_body"].format(
                name=self.cfg.display_name(owner),
                actor=self._actor_name(meta.actor),
                title=request.title,
                due=i18n.friendly_date(due, lang) if due else t["no_due"],
                url=self.approval_url(self.signer.sign(request)),
                expires=self._expires(exp),
            ),
        )
        return Outcome(applied=False, tier=RiskTier.MEDIUM, status="pending", waiting_for=[owner])

    async def decide_action(self, token: str, approve: bool) -> Outcome:
        """The owner's answer: create the task for them, or tell whoever asked."""
        if self.signer is None:
            raise RuntimeError("approvals need AGENT_PM_SIGNING_KEY")
        req = self.signer.verify_action(token)
        self._require_writes()

        def outcome(status: str, task: Task | None = None) -> Outcome:
            return Outcome(
                applied=status == "action_created",
                tier=RiskTier.MEDIUM,
                status=status,
                task=task,
                created=[task.ref] if task and status == "action_created" else [],
            )

        owner, source = req.approver, req.source
        gone = source is not None and self.cfg.source_of(source) is None
        if gone or owner not in self.cfg.people or not self.cfg.belongs(owner, source):
            return outcome("stale")
        project = source or self.cfg.project.repo or ""
        existing = await self._created_for(project, req.request_id)
        if existing:
            return outcome("already_applied", next(iter(existing.values())))
        if not approve:
            if req.actor in self.cfg.people and req.actor != owner:
                t = i18n.texts("meeting", self.cfg.language_of(req.actor))
                await self.notifier.notify(
                    req.actor,
                    t["declined_subject"].format(title=req.title),
                    t["declined_body"].format(
                        name=self.cfg.display_name(req.actor),
                        owner=self.cfg.display_name(owner),
                        title=req.title,
                    ),
                )
            return outcome("action_declined")
        lang = self.cfg.ticket_language_of(source)
        t = i18n.texts("meeting", lang)
        description = t["task_origin"].format(name=self._actor_name(req.actor))
        if req.about:
            description += "\n\n" + t["task_about"].format(task=req.about)
        # Not `create()`: that needs a lead. A person taking on work for themselves is
        # the one other way to a new work item, so the assignee is always the approver.
        task = await records.create_record(
            self.adapter,
            project,
            NewTask(
                title=req.title,
                description=description,
                assignees=[self.cfg.people[owner].login(owner, source)],
                due=req.due,
            ),
            AuditMeta(
                actor=req.actor,
                channel=req.channel,
                reason=req.reason,
                approved_by=owner,
                request_id=req.request_id,
                item_key="action",
                source=source,
            ),
            cfg=self.cfg,
        )
        return outcome("action_created", task)

    # ------------------------------------------------------------ plan drafts

    def _expires(self, exp: int) -> str:
        return datetime.fromtimestamp(exp, UTC).strftime("%Y-%m-%d %H:%M UTC")

    def _actor_name(self, actor: str) -> str:
        return self.cfg.display_name(actor) if actor in self.cfg.people else actor

    async def propose_plan(
        self,
        project: str,
        plan: Plan,
        meta: AuditMeta,
        *,
        kind: RecordType = RecordType.PLAN_DRAFT,
        preamble: str = "",
        fields: records.Fields | None = None,
    ) -> Outcome:
        """Write the plan as one draft item and ask the leads to approve it.

        The draft is a record (low-risk); nothing in it is created until a lead
        approves the exact plan they were shown. A change request (`kind`) is the
        same, with the request and its impact (`preamble`) above the plan."""
        self._require_writes()
        if self.signer is None:
            raise RuntimeError("approvals need AGENT_PM_SIGNING_KEY")
        if kind not in PLAN_KINDS:
            raise ValueError(f"{kind} can't carry a plan")
        lang = self.cfg.ticket_language_of(meta.source)
        goal = " ".join(plan.goal.split())
        title = f"{i18n.texts(PLAN_KINDS[kind], lang)['title']}: {goal}"
        if len(title) > 120:
            title = title[:119].rstrip() + "…"
        body = render_draft(plan, lang)
        if preamble.strip():
            body = f"{preamble.strip()}\n\n{body}"
        draft = await self.create(
            project, NewTask(title=title, description=body, type=kind), meta, fields=fields
        )
        return await self._request_plan(draft, plan, meta)

    async def _request_plan(self, draft: Task, plan: Plan, meta: AuditMeta) -> Outcome:
        assert self.signer is not None
        area = PLAN_KINDS.get(records.record_type(draft, self.cfg) or RecordType.PLAN_DRAFT, "plan")
        approvers = self.cfg.leads_of(draft.ref.source)
        exp = self.signer.now() + self.ttl
        request: PlanApproval | None = None
        for handle in approvers:
            request = PlanApproval(
                ref=draft.ref,
                digest=plan.digest(),
                reason=meta.reason,
                actor=meta.actor,
                channel=meta.channel,
                approver=handle,
                exp=exp,
            )
            lang = self.cfg.language_of(handle)
            await self.notifier.notify(
                handle,
                render(lang, f"{area}_approval_subject", label=draft.ref.label, title=draft.title),
                render(
                    lang,
                    f"{area}_approval_body",
                    name=self.cfg.display_name(handle),
                    actor=self._actor_name(meta.actor),
                    goal=" ".join(plan.goal.split()),
                    milestones=len(plan.milestones),
                    items=len(plan.items),
                    impact=inert(str(records.read_block(draft.description).get("impact") or "")),
                    url=self.approval_url(self.signer.sign(request)),
                    expires=self._expires(exp),
                ),
                ref=draft.ref,
            )
        if request is not None:
            lang = self.cfg.ticket_language_of(draft.ref.source)
            await self.adapter.add_comment(
                draft.ref,
                i18n.text(
                    area,
                    lang,
                    "pending",
                    milestones=len(plan.milestones),
                    items=len(plan.items),
                    names=self._names(approvers),
                ),
                meta.model_copy(
                    update={
                        "request_id": request.request_id,
                        "approved_by": None,
                        "source": draft.ref.source,
                    }
                ),
            )
        return Outcome(
            applied=False, tier=RiskTier.HIGH, status="pending", task=draft, waiting_for=approvers
        )

    async def decide_plan(self, token: str, approve: bool) -> Outcome:
        """Create (or decline) an approved plan draft after re-reading it."""
        if self.signer is None:
            raise RuntimeError("approvals need AGENT_PM_SIGNING_KEY")
        req = self.signer.verify_plan(token)
        draft = await self.adapter.get_task(req.ref)
        source = req.ref.source
        lang = self.cfg.ticket_language_of(source)
        name = self.cfg.display_name(req.approver)
        meta = AuditMeta(
            actor=req.actor,
            channel=req.channel,
            reason=req.reason,
            request_id=req.request_id,
            source=source,
        )

        def outcome(status: str, message: str = "", **kw: object) -> Outcome:
            return Outcome(
                applied=status == "applied",
                tier=RiskTier.HIGH,
                status=status,
                task=draft,
                message=message,
                **kw,
            )

        if req.approver not in self.cfg.people or req.approver not in self.cfg.leads_of(source):
            return outcome("stale", "You are no longer a lead for this plan.")
        kind = records.record_type(draft, self.cfg)
        if kind not in PLAN_KINDS:
            return outcome("stale", "This item is no longer a plan draft.")
        area = PLAN_KINDS[kind]
        for c in draft.comments:
            m = audit_meta_in(c.body, self.signer.key)
            if m is None or m.request_id != req.request_id:
                continue
            if "🙅" in c.body:
                return outcome("already_declined")
            if m.approved_by:
                return outcome("already_applied")
        if not approve:
            await self.adapter.add_comment(
                draft.ref, i18n.text(area, lang, "declined", name=name), meta
            )
            return outcome("declined")
        if draft.status in CLOSED_STATUSES:
            return outcome("stale", "The draft was closed.")
        plan = read_draft(draft.description)
        if plan is None:
            problem = draft_problem(draft.description) or "?"
            await self.adapter.add_comment(
                draft.ref, i18n.text(area, lang, "unreadable", problem=inert(problem)), meta
            )
            return outcome("unreadable", problem)
        if plan.digest() != req.digest:
            # Edited after the link was sent: ask again for what is there now.
            await self._request_plan(draft, plan, meta)
            return outcome("changed")
        created = await self._apply_plan(draft, plan, req)
        done = meta.model_copy(update={"approved_by": req.approver})
        if kind is RecordType.CHANGE_REQUEST:
            await self._link_change(draft, plan, created, done)
        listing = "\n".join(f"- {t.ref.label} {t.title}" for t in created)
        pr_url = await self._baseline(source, done)
        if pr_url:
            listing += "\n\n" + i18n.text("baseline", lang, "proposed", url=pr_url)
        await self.adapter.add_comment(
            draft.ref, f"{i18n.text(area, lang, 'created', name=name)}\n\n{listing}", done
        )
        await self.adapter.update_fields(draft.ref, TaskPatch(status=TaskStatus.DONE), done)
        return outcome("applied", created=[t.ref for t in created])

    async def _baseline(self, source: str | None, meta: AuditMeta) -> str | None:
        """After an approved plan or change: propose a new baseline (a pull request a
        lead merges). Never fails the approval itself: the work is already created."""
        from agentic_pm import baselines
        from agentic_pm.engine.dependencies import DependencyGraph
        from agentic_pm.raid import work_only

        try:
            project = baselines.project_of(self.cfg, source)
            graph = work_only(await DependencyGraph.build(self.adapter, project), self.cfg)
            if self.cfg.multi:
                graph = graph.subgraph(lambda t: t.ref.source == source)
            today = date.today()
            pr = await baselines.propose(self.cfg, self.adapter, graph, source, today, meta)
        except Exception:
            log.warning("baseline proposal failed", exc_info=True)
            return None
        return pr.url if pr else None

    async def _link_change(
        self, draft: Task, plan: Plan, created: list[Task], meta: AuditMeta
    ) -> None:
        """An approved change extends the task it was asked for: that task now also
        waits for the new work (its last items, the ones nothing else waits for)."""
        affects = records.read_block(draft.description).get("affects")
        if not isinstance(affects, str | int) or not str(affects).strip():
            return
        # The request was filed next to the task it extends: same tracker, project, source.
        ref = draft.ref.model_copy(update={"id": str(affects).strip().lstrip("#")})
        try:
            target = await self.adapter.get_task(ref)
        except TaskNotFoundError:
            return
        if target.status in CLOSED_STATUSES:
            return
        waited_on = {b for i in plan.items for b in i.blocked_by}
        by_key = dict(zip((i.key for i in plan.items), created, strict=True))
        for item in plan.items:
            if item.key not in waited_on:
                with contextlib.suppress(CreateNotSupportedError):
                    await self.link(by_key[item.key].ref, ref, meta)

    async def _apply_plan(self, draft: Task, plan: Plan, req: PlanApproval) -> list[Task]:
        """Milestones, then items in dependency order. An earlier run that stopped
        halfway is picked up: items already created for this approval are reused."""
        assert self.signer is not None
        source = draft.ref.source
        project = source or draft.ref.project
        lang = self.cfg.ticket_language_of(source)
        base = AuditMeta(
            actor=req.actor,
            channel=req.channel,
            reason=f"{req.reason} ({draft.ref.label})",
            approved_by=req.approver,
            request_id=req.request_id,
            source=source,
        )
        done = await self._created_for(project, req.request_id)
        milestones: dict[str, str] = {}
        for ms in plan.milestones:
            milestones[ms.key] = await self.milestone(
                project,
                " ".join(ms.title.split()),
                base.model_copy(update={"item_key": ms.key}),
                due=ms.due,
                description=inert(ms.description),
            )
        for item in plan.order():
            if item.key in done:
                continue
            owner = item.owner
            logins = (
                [self.cfg.people[owner].login(owner, source)]
                if owner in self.cfg.people and self.cfg.belongs(owner, source)
                else []
            )
            new = NewTask(
                title=" ".join(item.title.split()),
                description=item_description(item, lang),
                assignees=logins,
                due=item.due,
                estimate_hours=item.estimate_hours,
                milestone=milestones.get(item.milestone) if item.milestone else None,
                blocked_by=[done[b].ref for b in item.blocked_by],
            )
            done[item.key] = await self.create(
                project, new, base.model_copy(update={"item_key": item.key})
            )
        return [done[i.key] for i in plan.items]

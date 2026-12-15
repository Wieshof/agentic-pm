"""Inbound messages and the how-to loop.

`Router.handle()` decides what an inbound message means for its task:

| Message kind (Knowledge Extractor) | What happens                                        |
|------------------------------------|-----------------------------------------------------|
| solution                           | how-to section on the ticket, in ticket_language    |
| status / question / no LLM         | the note is added to the ticket as-is               |
| scope_change                       | change request with impact for the leads (#50)      |
| other (thanks, greetings)          | nothing is written                                  |

A message starting with `/plan` (or an email subject `Plan: …`) is a goal: it
becomes a plan draft for the leads (WBS generator, #48), whatever task it names.

Every write is a low-risk comment with the audit footer. Messages from
senders who are not in team.yaml are never acted on.

The same router serves email and chat (`msg.channel`); replies go back on the
channel the message came from. After filing the message, a status claim
that contradicts the tracker ("#12 is done" while it's open) becomes one
question to the person who can settle it (inconsistency triangulation, #15):

* chat, from the task owner: "Should I set it to done?" (reply yes/no)
* otherwise: a normal approval request to the owner (email can be forged,
  so an email claim never counts as the owner's confirmation)

`HowToLoop` asks whoever closed a task for a short explanation. Whether it has
already asked is read from its own audited comment on the ticket, so no state
is kept anywhere else.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import date

from agentic_pm import i18n
from agentic_pm.actions import Guard
from agentic_pm.adapters.base import (
    AuditMeta,
    Channel,
    ReadOnlyAdapterError,
    Task,
    TaskNotFoundError,
    TaskPatch,
    TaskRef,
    TaskStatus,
    TrackerEvent,
    TrackerEventKind,
)
from agentic_pm.audit import RiskTier, audit_meta_in
from agentic_pm.changes import propose_change
from agentic_pm.changes import summary as change_summary
from agentic_pm.chat import tags
from agentic_pm.config.team import TeamConfig
from agentic_pm.email_routing import InboundMessage
from agentic_pm.engine.triangulation import conflict, detect_claim
from agentic_pm.knowledge import HOWTO_MARKERS, analyze, render_howto, render_note
from agentic_pm.llm.base import LLMProvider
from agentic_pm.messages import channel_label, language_name, render, status_name, tracker_name
from agentic_pm.notify import Notifier
from agentic_pm.wbs import draft_and_propose, goal_of, question_lines

HOWTO_REQUEST = "howto-request"
CHAT_CHANNELS = (Channel.MATRIX, Channel.SIGNAL)


class Router:
    def __init__(
        self,
        cfg: TeamConfig,
        guard: Guard,
        notifier: Notifier,
        provider: LLMProvider | None = None,
        today: Callable[[], date] = date.today,
    ) -> None:
        self.cfg = cfg
        self.guard = guard
        self.adapter = guard.adapter
        self.notifier = notifier
        self.provider = provider
        self.today = today

    async def _reply(
        self, handle: str, msg: InboundMessage, ref: TaskRef | None, key: str, **kw: str
    ) -> None:
        lang = self.cfg.language_of(handle)
        text = render(lang, key, name=self.cfg.display_name(handle), **kw)
        await self._say(handle, msg, ref, text)

    async def _say(self, handle: str, msg: InboundMessage, ref: TaskRef | None, text: str) -> None:
        subject = msg.subject if msg.subject.lower().startswith("re:") else f"Re: {msg.subject}"
        if msg.channel is not Channel.EMAIL:
            subject = ""  # chat has no subject line
        await self.notifier.notify(
            handle,
            subject,
            text,
            ref=ref,
            in_reply_to=msg.message_id,
            channel=msg.channel.value,
        )

    async def handle(self, msg: InboundMessage) -> str:
        agent = (self.cfg.project.agent_email or "").lower()
        if agent and msg.sender == agent:
            return "ignored_self"
        if msg.handle is None:
            return "ignored_unknown_sender"
        if not msg.verified:
            return "ignored_unverified_sender"  # don't post in someone's name on a forged mail
        handle = msg.handle
        if (goal := goal_of(msg.subject, msg.text)) is not None:
            return await self.plan(msg, handle, goal)
        unknown = "ack_unknown_task" if msg.channel is Channel.EMAIL else "chat_unknown_task"
        if msg.ref is None or not self.cfg.belongs(handle, msg.ref.source):
            # A source the person isn't part of reads exactly like an unknown task,
            # so a reply never confirms that a strict source's task even exists.
            await self._reply(handle, msg, None, unknown)
            return "asked_for_task"
        try:
            task = await self.adapter.get_task(msg.ref)
        except TaskNotFoundError:
            await self._reply(handle, msg, None, unknown)
            return "asked_for_task"
        if not msg.text.strip():
            return "ignored_empty"

        ticket_lang = self.cfg.ticket_language_of(msg.ref.source)
        name = self.cfg.display_name(handle)
        channel = channel_label(msg.channel.value, ticket_lang)
        if msg.voice:
            channel += f" ({i18n.text('channels', ticket_lang, 'voice_note')})"
        analysis, problems = (None, ["no llm"])
        if self.provider is not None:
            analysis, problems = await analyze(
                self.provider,
                msg.text,
                task_title=task.title,
                author=name,
                ticket_language=ticket_lang,
            )
        ok = analysis is not None and not problems
        url = task.url or f"#{task.ref.id}"
        try:
            # "Thanks!" isn't worth a ticket comment. Longer messages are kept as a note
            # whatever the model says, so a crafted task title can't make updates vanish.
            if ok and analysis is not None and analysis.kind == "other" and _brief(msg.text):
                return "ignored_other"
            if ok and analysis is not None and analysis.kind == "solution":
                md = render_howto(
                    analysis,
                    ticket_language=ticket_lang,
                    author=name,
                    channel=channel,
                    source_language=self.cfg.language_of(handle),
                )
                meta = AuditMeta(
                    actor=handle,
                    channel=msg.channel,
                    reason=f"how-to from {msg.channel.value}",
                    source=msg.ref.source,
                )
                await self.guard.comment(msg.ref, md, meta)
                await self._reply(handle, msg, msg.ref, "ack_howto", id=task.ref.id, url=url)
                checked = await self.triangulate(msg, task, handle)
                return f"howto+{checked}" if checked else "howto"
            note = render_note(msg.text, ticket_language=ticket_lang, author=name, channel=channel)
            meta = AuditMeta(
                actor=handle,
                channel=msg.channel,
                reason=f"note from {msg.channel.value}",
                source=msg.ref.source,
            )
            await self.guard.comment(msg.ref, note, meta)
        except ReadOnlyAdapterError:
            return "writes_disabled"
        if ok and analysis is not None and analysis.kind == "scope_change":
            leads = self.cfg.leads_of(msg.ref.source)
            if self.guard.signer is not None and leads:
                change = await self.change_request(msg, task, handle, channel)
                if change is not None:
                    return change
            for lead in leads:
                lang = self.cfg.language_of(lead)
                await self.notifier.notify(
                    lead,
                    render(lang, "scope_lead_subject", requester=name),
                    render(
                        lang,
                        "scope_lead_body",
                        name=self.cfg.display_name(lead),
                        requester=name,
                        id=task.ref.id,
                        title=task.title,
                        quote=msg.text.strip().replace("\n", "\n> "),
                    ),
                    ref=msg.ref,
                )
            names = ", ".join(self.cfg.display_name(lead) for lead in leads)
            await self._reply(handle, msg, msg.ref, "ack_scope", leads=names)
            return "scope_flagged"
        await self._reply(handle, msg, msg.ref, "ack_note", id=task.ref.id, url=url)
        checked = await self.triangulate(msg, task, handle)
        return f"note+{checked}" if checked else "note"

    async def change_request(
        self, msg: InboundMessage, task: Task, handle: str, channel: str
    ) -> str | None:
        """New scope (#50): a change request with its timeline impact for the leads.
        None if the tracker can't take one; the caller then only tells the leads."""
        assert msg.ref is not None
        name = self.cfg.display_name(handle)
        meta = AuditMeta(
            actor=handle,
            channel=msg.channel,
            reason=f"change request from {msg.channel.value}",
            source=msg.ref.source,
        )
        try:
            _, impact, out = await propose_change(
                self.guard,
                self.provider,
                msg.text,
                task,
                meta,
                requester=name,
                channel=channel,
                today=self.today(),
            )
        except ReadOnlyAdapterError:
            return None
        assert out.task is not None
        leads = self.cfg.leads_of(msg.ref.source)
        await self._reply(
            handle,
            msg,
            out.task.ref,
            "ack_change",
            label=out.task.ref.label,
            leads=", ".join(self.cfg.display_name(lead) for lead in leads),
            impact=change_summary(impact, task, self.cfg.language_of(handle)),
        )
        return "change_requested"

    async def plan(self, msg: InboundMessage, handle: str, goal: str) -> str:
        """`/plan <goal>`: draft a plan for the leads to approve (WBS generator, #48).

        Anyone in the team may ask; nothing but the draft is created until a lead
        approves it. The open questions come back in the reply."""
        lang = self.cfg.language_of(handle)
        t = i18n.texts("wbs", lang)
        name = self.cfg.display_name(handle)
        source = msg.ref.source if msg.ref is not None else None
        if self.cfg.multi:
            if source is None:
                mine = [k for k in self.cfg.sources if self.cfg.belongs(handle, k)]
                source = mine[0] if len(mine) == 1 else None
            if source is None or not self.cfg.belongs(handle, source):
                await self._say(handle, msg, None, t["which_source"].format(name=name))
                return "plan_which_source"
        meta = AuditMeta(
            actor=handle,
            channel=msg.channel,
            reason=f"plan requested by {msg.channel.value}",
            source=source,
        )
        try:
            wbs, sched, out = await draft_and_propose(
                self.guard, self.provider, goal, meta, ask_sponsor=False
            )
        except ReadOnlyAdapterError:
            await self._say(handle, msg, None, t["no_writes"].format(name=name))
            return "writes_disabled"
        assert out.task is not None
        plan, label = sched.plan, out.task.ref.label
        if wbs.skeleton:
            text = t["ack_skeleton"].format(name=name, label=label)
        else:
            text = t["ack_plan"].format(
                name=name, label=label, milestones=len(plan.milestones), items=len(plan.items)
            )
        if plan.questions:
            text += f"\n\n{t['questions_intro']}\n{question_lines(plan)}"
        await self._say(handle, msg, out.task.ref, text)
        return "plan_skeleton" if wbs.skeleton else "plan_drafted"

    async def triangulate(self, msg: InboundMessage, task: Task, handle: str) -> str | None:
        """Ask once when a status claim in `msg` contradicts the tracker (#15)."""
        claim = detect_claim(msg.text)
        found = conflict(task, claim) if claim else None
        signer = self.guard.signer
        if found is None or signer is None or not self.adapter.capabilities.writes:
            return None
        lang = self.cfg.language_of(handle)
        common = {
            "id": task.ref.id,
            "title": task.title,
            "status": status_name(task.status, lang),
            "new": status_name(found.proposed, lang),
            "tracker": tracker_name(self.cfg.tracker_of(task.ref.source)),
        }
        approvers = self.guard._approvers(task, RiskTier.MEDIUM)
        if msg.channel in CHAT_CHANNELS and handle in approvers:
            tag = tags.proposal(
                signer.key,
                task.ref.id,
                "status",
                found.proposed.value,
                task.ref.source,
                approver=handle,
            )
            text = render(lang, "confirm_status_self", evidence=found.claim.evidence, **common)
            await self.notifier.notify(
                handle, "", f"{text}\n\n{tag.render()}", channel=msg.channel.value
            )
            return "status_confirm_asked"
        meta = AuditMeta(
            actor=handle,
            channel=msg.channel,
            reason=f"{self.cfg.display_name(handle)}: “{found.claim.evidence}”",
            source=task.ref.source,
        )
        outcome = await self.guard.propose(task.ref, TaskPatch(status=found.proposed), meta)
        if outcome.status != "pending":
            return None
        names = ", ".join(self.cfg.display_name(h) for h in outcome.waiting_for or [])
        await self._reply(handle, msg, msg.ref, "status_check_asked", names=names, **common)
        return "status_check_requested"


def _brief(text: str) -> bool:
    return len(text.split()) <= 8


class HowToLoop:
    """Ask for a short how-to when a task is closed (KPI: ≥ 50 % of closed tickets)."""

    def __init__(self, cfg: TeamConfig, guard: Guard, notifier: Notifier) -> None:
        self.cfg = cfg
        self.guard = guard
        self.adapter = guard.adapter
        self.notifier = notifier

    async def on_event(self, evt: TrackerEvent) -> None:
        if evt.kind is TrackerEventKind.UPDATED and "closed" in evt.changed_fields:
            await self.ask(evt.ref)

    async def ask(self, ref: TaskRef) -> list[str]:
        task = await self.adapter.get_task(ref)
        if task.status is not TaskStatus.DONE:
            return []
        for c in task.comments:
            if any(m in c.body for m in HOWTO_MARKERS):
                return []
            key = self.guard.signer.key if self.guard.signer else None
            if (meta := audit_meta_in(c.body, key)) is not None and meta.reason == HOWTO_REQUEST:
                return []
        handles = [
            h
            for login in task.assignees
            if (h := self.cfg.handle_for_login(login, ref.source))
            and self.cfg.people[h].channels.email
        ]
        ticket_lang = self.cfg.ticket_language_of(ref.source)
        for h in handles:
            lang = self.cfg.language_of(h)
            await self.notifier.notify(
                h,
                render(lang, "howto_subject", id=task.ref.id),
                render(
                    lang,
                    "howto_body",
                    name=self.cfg.display_name(h),
                    id=task.ref.id,
                    title=task.title,
                    ticket_language=language_name(ticket_lang, lang),
                ),
                ref=ref,
            )
        if handles:
            names = ", ".join(self.cfg.display_name(h) for h in handles)
            meta = AuditMeta(
                actor="agent", channel=Channel.SYSTEM, reason=HOWTO_REQUEST, source=ref.source
            )
            with contextlib.suppress(ReadOnlyAdapterError):  # read-only: ask anyway
                await self.guard.comment(
                    ref, render(ticket_lang, "howto_asked_comment", names=names), meta
                )
        return handles

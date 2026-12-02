"""The last line of every agent chat message about a task, e.g. ``— #12``.

Chat has no Reply-To or Message-ID, so the agent's own message carries what a
reply needs, the same stateless trick as for email (docs/data-model.md):

    — #12                                  the task
    — #12 · due?                           a question whose answer is a date
    — #12 · estimate?                      … or an estimate
    — #12 · set status done · 6938c1f0…    a proposed change, waiting for "yes"
    — eng#12                               the same with several trackers (ADR-0006)

A proposal is HMAC-signed with AGENT_PM_SIGNING_KEY. Signal lets the sender's
app supply the quoted text, so without the signature someone could quote a
"proposal" the agent never made. Matrix quotes are fetched from the server,
but are checked the same way. The signature also binds the person it was made
for and an expiry (the first 8 hex digits), so a seen tag can't be replayed by
someone else or weeks later.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from datetime import date
from typing import Literal

from pydantic import BaseModel

from agentic_pm.adapters.base import TaskPatch, TaskStatus

Ask = Literal["due", "estimate"]
Field = Literal["due", "estimate", "status"]

_TAG = re.compile(
    r"^— (?P<source>[a-z][a-z0-9_-]*)?#(?P<id>[A-Za-z0-9][A-Za-z0-9_-]*)"
    r"(?: · (?P<ask>due|estimate)\?"
    r"| · set (?P<field>due|estimate|status) (?P<value>[A-Za-z0-9_.-]+) · (?P<sig>[0-9a-f]{40}))?"
    r"\s*$"
)


class Tag(BaseModel):
    id: str
    source: str | None = None
    ask: Ask | None = None
    field: Field | None = None
    value: str | None = None
    sig: str | None = None

    @property
    def label(self) -> str:
        return f"{self.source or ''}#{self.id}"

    def render(self) -> str:
        if self.field and self.value and self.sig:
            return f"— {self.label} · set {self.field} {self.value} · {self.sig}"
        if self.ask:
            return f"— {self.label} · {self.ask}?"
        return f"— {self.label}"


TTL = 72 * 3600  # like approval links


def _mac(
    key: str | bytes, task_id: str, field: str, value: str, source: str | None, who: str, exp: str
) -> str:
    task = f"{source}#{task_id}" if source else task_id
    msg = f"agent-pm-chat-v2|{task}|{field}|{value}|{who}|{exp}".encode()
    k = key.encode() if isinstance(key, str) else key
    return hmac.new(k, msg, hashlib.sha256).hexdigest()[:32]


def proposal(
    key: str | bytes,
    task_id: str,
    field: Field,
    value: str,
    source: str | None = None,
    *,
    approver: str,
    now: float | None = None,
) -> Tag:
    """A change offered to `approver` only, valid for TTL seconds."""
    exp = f"{int((time.time() if now is None else now) + TTL):08x}"
    return Tag(
        id=task_id,
        source=source,
        field=field,
        value=value,
        sig=exp + _mac(key, task_id, field, value, source, approver, exp),
    )


def parse(text: str | None) -> Tag | None:
    """The tag on the last tagged line of an agent message, if any."""
    for line in reversed((text or "").strip().splitlines()):
        m = _TAG.match(line.strip())
        if m:
            return Tag(**{k: v for k, v in m.groupdict().items() if v is not None})
    return None


def verified_patch(
    tag: Tag, key: str | bytes | None, *, approver: str, now: float | None = None
) -> TaskPatch | None:
    """The change a proposal tag stands for, only if it was signed for `approver`
    and hasn't expired."""
    if not (key and tag.field and tag.value and tag.sig and len(tag.sig) == 40):
        return None
    exp, mac = tag.sig[:8], tag.sig[8:]
    if int(exp, 16) < (time.time() if now is None else now):
        return None
    expected = _mac(key, tag.id, tag.field, tag.value, tag.source, approver, exp)
    if not hmac.compare_digest(mac, expected):
        return None
    try:
        if tag.field == "due":
            return TaskPatch(due=date.fromisoformat(tag.value))
        if tag.field == "estimate":
            return TaskPatch(estimate_hours=float(tag.value))
        return TaskPatch(status=TaskStatus(tag.value))
    except ValueError:
        return None

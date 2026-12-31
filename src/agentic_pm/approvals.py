"""Signed approval tokens: approvals without a database.

A change that needs someone's OK is packed into a token signed with
`AGENT_PM_SIGNING_KEY` (HMAC-SHA256). The token carries the task, the patch,
who may approve it, when it expires and a snapshot of the fields it touches.
Approving re-checks that snapshot against the live task: if anything changed
in the meantime, the approval is "stale" and nothing is applied. That also
makes approving the same token twice harmless.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from agentic_pm.adapters.base import Channel, Task, TaskPatch, TaskRef

DEFAULT_TTL = 72 * 3600
PATCH_FIELDS = ("status", "due", "estimate_hours", "assignees")


class InvalidToken(ValueError):
    pass


class ExpiredToken(InvalidToken):
    pass


class ApprovalRequest(BaseModel):
    v: int = 1
    ref: TaskRef
    patch: TaskPatch
    before: dict[str, Any]
    tier: str
    reason: str
    actor: str
    channel: Channel
    approver: str  # team.yaml handle
    exp: int

    @property
    def request_id(self) -> str:
        raw = json.dumps(
            [str(self.ref), self.patch.model_dump(mode="json"), self.reason, self.exp],
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:12]


class PlanApproval(BaseModel):
    """A whole plan draft, approved by one lead. Carries only the draft and its hash."""

    v: int = 2
    kind: Literal["plan"] = "plan"
    ref: TaskRef
    digest: str
    reason: str
    actor: str
    channel: Channel
    approver: str
    exp: int

    @property
    def request_id(self) -> str:
        raw = json.dumps(["plan", str(self.ref), self.digest, self.exp])
        return hashlib.sha256(raw.encode()).hexdigest()[:12]


class ActionApproval(BaseModel):
    """An action item from meeting notes. The link carries all of it: nothing exists in
    the tracker until the one person who would own it says yes."""

    v: int = 3
    kind: Literal["action"] = "action"
    title: str
    due: date | None = None
    source: str | None = None
    about: str | None = None  # label of the task the notes were about
    reason: str
    actor: str
    channel: Channel
    approver: str  # the owner
    exp: int

    @property
    def request_id(self) -> str:
        raw = json.dumps(
            ["action", self.source, self.title, str(self.due), self.approver, self.exp]
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:12]


AnyApproval = ApprovalRequest | PlanApproval | ActionApproval
_KINDS: dict[str, type[PlanApproval] | type[ActionApproval]] = {
    "plan": PlanApproval,
    "action": ActionApproval,
}


def snapshot(task: Task, patch: TaskPatch) -> dict[str, Any]:
    """Current values of exactly the fields the patch wants to change."""
    data = task.model_dump(mode="json")
    out: dict[str, Any] = {}
    for field in PATCH_FIELDS:
        if getattr(patch, field) is not None:
            value = data[field]
            out[field] = sorted(value) if isinstance(value, list) else value
    return out


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


MIN_KEY_BYTES = 32  # 256 bits: an observed token must not allow guessing the key offline


class Signer:
    def __init__(self, key: str | bytes, clock: Any = time.time) -> None:
        if not key:
            raise ValueError("AGENT_PM_SIGNING_KEY is not set; approvals need it")
        self._key = key.encode() if isinstance(key, str) else key
        if len(self._key) < MIN_KEY_BYTES:
            raise ValueError(
                f"AGENT_PM_SIGNING_KEY is too short ({len(self._key)} bytes); use at least "
                f"{MIN_KEY_BYTES}, e.g. `python -c 'import secrets; print(secrets.token_hex(32))'`"
            )
        self._clock = clock

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Signer:
        env = dict(os.environ) if env is None else env
        return cls(env.get("AGENT_PM_SIGNING_KEY", ""))

    @property
    def key(self) -> bytes:
        return self._key

    def now(self) -> int:
        return int(self._clock())

    def sign(self, request: AnyApproval) -> str:
        body = _b64(request.model_dump_json().encode())
        sig = _b64(hmac.new(self._key, body.encode(), hashlib.sha256).digest())
        return f"{body}.{sig}"

    def verify_any(self, token: str) -> AnyApproval:
        """A field change, a plan draft or an action item, whichever this token signs."""
        try:
            body, sig = token.split(".", 1)
        except ValueError:
            raise InvalidToken("malformed token") from None
        expected = _b64(hmac.new(self._key, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            raise InvalidToken("signature mismatch")
        try:
            data = json.loads(_unb64(body))
            kind = data.get("kind") if isinstance(data, dict) else None
            model = _KINDS.get(kind, ApprovalRequest) if kind else ApprovalRequest
            request: AnyApproval = model.model_validate(data)
        except (ValidationError, ValueError) as e:
            raise InvalidToken("unreadable token") from e
        if request.exp < self.now():
            raise ExpiredToken("this approval link has expired")
        return request

    def verify(self, token: str) -> ApprovalRequest:
        request = self.verify_any(token)
        if not isinstance(request, ApprovalRequest):
            raise InvalidToken("this link approves a plan draft or an action item, not a change")
        return request

    def verify_plan(self, token: str) -> PlanApproval:
        request = self.verify_any(token)
        if not isinstance(request, PlanApproval):
            raise InvalidToken("this link approves something else, not a plan draft")
        return request

    def verify_action(self, token: str) -> ActionApproval:
        request = self.verify_any(token)
        if not isinstance(request, ActionApproval):
            raise InvalidToken("this link approves something else, not an action item")
        return request

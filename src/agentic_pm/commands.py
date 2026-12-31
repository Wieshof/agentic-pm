"""Requests people write to the agent: `/decision …`, `/notes …`, `/agenda`, `/why …`.

The words come from every language file, so `/entscheidung` works like `/decision`.
A new email can use the subject instead (`Decision: …`, `Meeting notes: …`). `/plan`
has its own reader in agentic_pm.wbs.
"""

from __future__ import annotations

import re
from typing import Literal

from agentic_pm import i18n

Command = Literal["decision", "notes", "agenda", "why"]
COMMANDS: tuple[Command, ...] = ("decision", "notes", "agenda", "why")
BY_SUBJECT: tuple[Command, ...] = ("decision", "notes")  # `Decision: …` as an email subject


@i18n.cached
def _patterns() -> dict[Command, tuple[re.Pattern[str], re.Pattern[str]]]:
    return {
        c: (
            re.compile(rf"^/(?:{i18n.alternation('cmd_' + c)})(?!\w)[:\s]*(.*)$", re.I | re.S),
            re.compile(rf"^(?:{i18n.alternation('cmd_' + c)})\s*:\s*(.*)$", re.I | re.S),
        )
        for c in COMMANDS
    }


def command_of(subject: str, text: str) -> tuple[Command, str] | None:
    """(command, what comes after it), or None for an ordinary message."""
    for c, (slash, _) in _patterns().items():
        if m := slash.match(text.strip()):
            return c, m[1].strip()
    for c in BY_SUBJECT:
        if m := _patterns()[c][1].match(subject.strip()):
            # A decision's subject is the decision; the notes' subject is just a topic.
            head = m[1].strip() if c == "decision" else ""
            return c, f"{head}\n\n{text.strip()}".strip()
    return None


def is_command(text: str) -> bool:
    return bool(re.match(r"^\s*/[^\W\d_]", text))


def asks_why(text: str) -> bool:
    """ "Why did we …?" written as a normal, short question."""
    t = " ".join(text.split())
    return len(t) <= 300 and bool(re.match(rf"^(?:{i18n.alternation('why_did_we')})\b", t, re.I))

"""Requests people write to the agent: `/decision …`, `/notes …`, `/agenda`, `/why …`,
and for leads `/lessons` and `/closure`.

The words come from every language file, so `/entscheidung` works like `/decision`.
A new email can use the subject instead (`Decision: …`, `Meeting notes: …`). `/plan`
has its own reader in agentic_pm.wbs.

Nobody says a slash out loud, so voice notes go through `spoken()` first: "Decision:
we go with B" or "Please make a plan for the open day" become the same commands.
"""

from __future__ import annotations

import re
from typing import Literal

from agentic_pm import i18n

Command = Literal["decision", "notes", "agenda", "why", "lessons", "closure"]
COMMANDS: tuple[Command, ...] = ("decision", "notes", "agenda", "why", "lessons", "closure")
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


@i18n.cached
def _spoken() -> list[tuple[str, list[re.Pattern[str]]]]:
    """Per command, ways to say it. Deliberately narrow: "the plan is fine" or "the
    decision is still open" are ordinary updates, and must stay that."""
    polite = rf"(?:(?:{i18n.alternation('spoken_polite')})\b[\s,.!]*)*"
    ask = rf"(?:{i18n.alternation('spoken_ask')})"
    make = rf"(?:{i18n.alternation('spoken_make')})"
    made = rf"(?:{i18n.alternation('spoken_make_end')})"
    new = rf"(?:{i18n.alternation('spoken_new')})"
    about = rf"(?:{i18n.alternation('spoken_about')})"
    few = r"(?:\s+[^\W\d_]+){0,3}?"  # "a", "bitte einen", "down the"
    flags = re.I | re.S
    out = []
    for name, key in (("plan", "spoken_plan"), *((c, f"cmd_{c}") for c in COMMANDS)):
        if name == "why":
            continue  # "Why did we …?" already works as a normal sentence
        noun = rf"(?:{i18n.alternation(key)})"
        start = rf"^{polite}(?:{ask}{few}\s+)?{make}{few}"
        forms = [
            rf"^{polite}(?:{i18n.alternation('spoken_slash')})\s+{noun}\b[\s:,.]*(?P<rest>.*)$",
            rf"^{polite}{noun}\s*[:,.\u2013-]\s*(?P<rest>.+)$",
        ]
        alone = rf"^{polite}{noun}[\s,.!?]*(?:{polite})$"
        if name in ("lessons", "closure"):
            forms = [forms[0], alone]
        elif name == "agenda":
            forms = [
                forms[0],
                alone,
                rf"{start}\s+{noun}\b",
                rf"^{polite}{ask}{few}\s+{noun}\b.*\b{made}[\s.?!]*$",
            ]
        elif name == "plan":
            forms += [
                rf"{start}\s+{new}\s+{noun}\s+{about}\s+(?P<rest>.+)$",
                rf"^{polite}{ask}{few}\s+{new}\s+{noun}\s+{about}\s+(?P<rest>.+?)"
                rf"\s+{made}[\s.?!]*$",
            ]
        else:
            forms.append(rf"{start}\s+{noun}(?:\s+[^\W\d_]+)?\s*[:,.]\s*(?P<rest>.+)$")
        out.append((name, [re.compile(f, flags) for f in forms]))
    return out


def spoken(text: str) -> str | None:
    """A voice note's transcript as a written command (`/plan …`), or None."""
    text = text.strip()
    for name, forms in _spoken():
        for form in forms:
            if m := form.match(text):
                return f"/{name} {m.groupdict().get('rest') or ''}".strip()
    return None


def is_command(text: str) -> bool:
    return bool(re.match(r"^\s*/[^\W\d_]", text))


def asks_why(text: str) -> bool:
    """ "Why did we …?" written as a normal, short question."""
    t = " ".join(text.split())
    return len(t) <= 300 and bool(re.match(rf"^(?:{i18n.alternation('why_did_we')})\b", t, re.I))

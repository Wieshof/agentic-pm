"""Knowledge Extractor: turn "here's how I fixed it" into a how-to on the ticket.

One local-model call classifies an inbound message and, for solutions,
extracts problem / root cause / fix / verification **in the ticket language**
(project.ticket_language), whatever language the person wrote in. A guard
rejects invented ticket ids, empty fixes, overly long fields and output in
the wrong language; the caller then falls back to posting the note as-is.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from agentic_pm import i18n
from agentic_pm.llm.base import ChatMessage, LLMError, LLMProvider
from agentic_pm.messages import language_name

Kind = Literal["solution", "status", "question", "scope_change", "decision", "other"]
KINDS: tuple[str, ...] = ("solution", "status", "question", "scope_change", "decision", "other")
MAX_FIELD = 300
TICKET_ID = re.compile(r"#([A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?)")  # 12, P-7, APP-12
_WORD = re.compile(r"[^\W\d_]+")  # letters in any script


SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": list(KINDS)},
        "problem": {"type": "string"},
        "root_cause": {"type": "string"},
        "fix": {"type": "string"},
        "verification": {"type": "string"},
    },
    "required": ["kind", "problem", "root_cause", "fix", "verification"],
    "additionalProperties": False,
}


class Analysis(BaseModel):
    kind: Kind
    problem: str = ""
    root_cause: str = ""
    fix: str = ""
    verification: str = ""


def detect_language(text: str) -> str | None:
    """Rough guess from each language's stopwords; None if unclear (short or unknown)."""
    words = [w.lower() for w in _WORD.findall(text)]
    stop = i18n.words_by_language("stopwords")
    if len(words) < 4 or len(stop) < 2:
        return None
    scores = {lang: sum(w in s for w in words) for lang, s in stop.items()}
    best = max(scores, key=lambda k: scores[k])
    other = min(scores.values())
    if scores[best] < 2 or scores[best] < other + 2:  # needs a clear margin
        return None
    return best


def build_messages(
    message: str, task_title: str, author: str, ticket_language: str
) -> list[ChatMessage]:
    lang = language_name(ticket_language, "en")
    return [
        ChatMessage(
            role="system",
            content=(
                "You read one message a team member sent about a task. Classify it as one of: "
                "solution (explains how something was fixed or done), status (news about "
                "progress or timing), question, scope_change (asks for new or extra work), "
                "decision (says that something was decided or agreed, not a proposal), "
                "other (thanks, greetings or acknowledgements without new information).\n"
                f"For a solution, fill problem, root_cause, fix and verification in {lang}, "
                "translating if the message is in another language. Use short phrases. Use only "
                "facts from the message; keep numbers and names exactly; leave a field empty "
                "if the message doesn't say it. Never invent ticket numbers. For other kinds "
                "leave all four fields empty.\n"
                'Answer as JSON: {"kind": ..., "problem": ..., "root_cause": ..., '
                '"fix": ..., "verification": ...}'
            ),
        ),
        ChatMessage(
            role="user",
            content=json.dumps(
                {"task": task_title, "author": author, "message": message}, ensure_ascii=False
            ),
        ),
    ]


def check_analysis(a: Analysis, message: str, task_title: str, ticket_language: str) -> list[str]:
    problems: list[str] = []
    fields = {k: getattr(a, k) for k in ("problem", "root_cause", "fix", "verification")}
    if a.kind == "solution" and not a.fix.strip():
        problems.append("solution without a fix")
    for name, value in fields.items():
        if len(value) > MAX_FIELD:
            problems.append(f"{name} too long")
    known = set(TICKET_ID.findall(message + " " + task_title))
    invented = {i for v in fields.values() for i in TICKET_ID.findall(v)} - known
    if invented:
        problems.append(f"invented ticket ids: {sorted('#' + i for i in invented)}")
    if a.kind == "solution":
        written = " ".join(fields.values())
        detected = detect_language(written)
        target = ticket_language.split("-")[0]
        if detected and target in i18n.words_by_language("stopwords") and detected != target:
            problems.append(f"written in {detected}, expected {target}")
    return problems


async def analyze(
    provider: LLMProvider,
    message: str,
    *,
    task_title: str,
    author: str,
    ticket_language: str,
) -> tuple[Analysis | None, list[str]]:
    try:
        out = await provider.complete(
            build_messages(message, task_title, author, ticket_language),
            json_schema=SCHEMA,
            max_tokens=600,
        )
        analysis = Analysis.model_validate(json.loads(out.text))
    except (LLMError, ValueError, ValidationError) as e:
        return None, [f"llm error: {e}"]
    return analysis, check_analysis(analysis, message, task_title, ticket_language)


# Recognises an existing how-to in any language the agent speaks.
HOWTO_MARKERS = i18n.every("howto", "title")


def _t(lang: str) -> i18n.Texts:
    return i18n.texts("howto", lang)


def render_howto(
    a: Analysis, *, ticket_language: str, author: str, channel: str, source_language: str | None
) -> str:
    t = _t(ticket_language)
    lines = [t["title"]]
    for key in ("problem", "root_cause", "fix", "verification"):
        # Model output derived from untrusted text: one line each, so it can't add
        # headings, blocks or lines of its own to the ticket.
        value = inert(" ".join(getattr(a, key).split()))
        if value:
            lines.append(f"- **{t[key]}:** {value}")
    lang_note = ""
    if source_language and source_language.split("-")[0] != ticket_language.split("-")[0]:
        lang_note = t["lang_note"].format(lang=language_name(source_language, ticket_language))
    lines += ["", t["source"].format(author=author, channel=channel, lang_note=lang_note)]
    return "\n".join(lines)


_IMAGE = re.compile(r"!\[")


def inert(text: str) -> str:
    """Untrusted text, safe to quote on a ticket: images become plain links (no
    tracking pixels load) and HTML tags are shown as text, never rendered."""
    return _IMAGE.sub("[", text).replace("<", "&lt;").replace(">", "&gt;")


def render_note(text: str, *, ticket_language: str, author: str, channel: str) -> str:
    quoted = "\n".join(f"> {line}" if line else ">" for line in inert(text).strip().splitlines())
    return f"{_t(ticket_language)['note_title'].format(author=author, channel=channel)}\n\n{quoted}"

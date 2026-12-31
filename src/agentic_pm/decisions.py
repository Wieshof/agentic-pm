"""Decision log (#51): what was decided, kept where the team works, and findable later.

A decision is an ordinary `type:decision` item in the tracker (ADR-0003), or, with
`project.decision_log: repo`, a Markdown file `.agent-pm/decisions/NNNN-title.md`
that counts once someone merges its pull request. Either way it reads like this::

    > We ship without the CSV export.

    **Why:** Finance only needs it in March.

    ```agent-pm
    decided: 2026-12-07
    about: '#12'
    ```

An open item still stands; closing it means the decision no longer applies.

`search()` answers "why did we decide X?" by matching words. There is no model in
it: the answer is the recorded text and where to find it, or "I found nothing".
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date
from typing import TYPE_CHECKING

from pydantic import BaseModel

from agentic_pm import i18n, records
from agentic_pm.adapters.base import (
    CLOSED_STATUSES,
    AuditMeta,
    NewTask,
    RecordType,
    RepoFile,
    RepoReader,
    RepoWriter,
    Task,
    TrackerAdapter,
)
from agentic_pm.audit import AUDIT_FOOTER_PATTERN
from agentic_pm.baselines import project_of
from agentic_pm.knowledge import inert

if TYPE_CHECKING:
    from agentic_pm.actions import Guard
    from agentic_pm.config.team import TeamConfig

DIR = ".agent-pm/decisions"
MAX_FILES = 200  # newest decision files read per search
MAX_FILE = 100_000
MAX_ANSWERS = 3
_FILE = re.compile(r"^(\d{4})-[^/]*\.md$")
_WORD = re.compile(r"[^\W_]+")
_LABEL = re.compile(r"(?:[a-z][a-z0-9_-]*)?#[A-Za-z0-9_-]+")


class NewDecision(BaseModel):
    text: str
    reason: str = ""


class Decision(BaseModel):
    title: str
    text: str  # what was written, without the agent's bookkeeping
    where: str  # "#15" or the file path
    url: str | None = None
    source: str | None = None
    decided: date | None = None
    about: str = ""
    current: bool = True  # False: the item was closed


# ------------------------------------------------------------------- writing


def _one_line(text: str) -> str:
    return " ".join(inert(text).split())


def _short(text: str, limit: int = 90) -> str:
    line = _one_line(text)
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def render(
    new: NewDecision, *, lang: str, author: str, channel: str, about: Task | None, today: date
) -> str:
    """The body of a decision: the words as a quote (untrusted), the reason, the origin."""
    t = i18n.texts("decision", lang)
    quoted = "\n".join(f"> {x}" if x else ">" for x in inert(new.text).strip().splitlines())
    lines = [quoted, ""]
    if new.reason.strip():
        lines += [f"**{t['why']}:** {_one_line(new.reason)}", ""]
    lines.append(t["recorded"].format(name=_one_line(author), channel=channel))
    fields: dict[str, records.Scalar] = {"decided": today}
    if about is not None:
        fields["about"] = about.ref.label
    return records.write_block("\n".join(lines), fields)


def _slug(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text.replace("ß", "ss")).encode("ascii", "ignore")
    words = re.findall(r"[a-z0-9]+", plain.decode().lower())
    return "-".join(words)[:50].strip("-") or "decision"


async def record(
    guard: Guard,
    project: str,
    new: list[NewDecision],
    meta: AuditMeta,
    *,
    author: str,
    channel: str,
    today: date,
    about: Task | None = None,
) -> list[str]:
    """Write decisions down; returns where each one is (`#15 …`, or the pull request).
    Low-risk and audited: anyone can edit or close one."""
    cfg = guard.cfg
    lang = cfg.ticket_language_of(meta.source)
    t = i18n.texts("decision", lang)

    def body(d: NewDecision) -> str:
        return render(d, lang=lang, author=author, channel=channel, about=about, today=today)

    if cfg.project.decision_log == "repo":
        url = await _propose_files(guard, project_of(cfg, meta.source), new, body, meta, lang)
        where = [f"{_short(d.text)} ({url})" for d in new]
        labels = url
    else:
        made = [
            await guard.create(
                project,
                NewTask(
                    title=f"{t['title']}: {_short(d.text)}",
                    description=body(d),
                    type=RecordType.DECISION,
                ),
                meta,
            )
            for d in new
        ]
        where = [f"{m.ref.label} {_short(d.text)}" for m, d in zip(made, new, strict=True)]
        labels = ", ".join(m.ref.label for m in made)
    if about is not None and new:
        await guard.comment(about.ref, t["noted_on_task"].format(where=labels), meta)
    return where


async def _propose_files(
    guard: Guard,
    project: str,
    new: list[NewDecision],
    body: object,
    meta: AuditMeta,
    lang: str,
) -> str:
    from agentic_pm.adapters.base import CreateNotSupportedError

    adapter = guard.adapter
    assert callable(body)
    if not isinstance(adapter, RepoWriter) or not adapter.capabilities.writes or not project:
        raise CreateNotSupportedError(
            "decision_log: repo needs a tracker with a repository the agent can write to"
        )
    t = i18n.texts("decision", lang)
    numbers = [0]
    if isinstance(adapter, RepoReader):
        for path in await adapter.list_files(project, DIR):
            if m := _FILE.match(path.rsplit("/", 1)[-1]):
                numbers.append(int(m.group(1)))
    files = [
        RepoFile(
            path=f"{DIR}/{max(numbers) + i:04d}-{_slug(d.text)}.md",
            content=f"# {_short(d.text)}\n\n{body(d)}\n",
        )
        for i, d in enumerate(new, 1)
    ]
    digest = hashlib.sha256("\0".join(f.content for f in files).encode()).hexdigest()[:8]
    pr = await adapter.open_pull_request(
        project,
        branch=f"agent-pm/decisions-{digest}",
        title=f"{t['title']}: {_short(new[0].text, 60)}",
        body=t["pr_body"],
        files=files,
        meta=meta,
    )
    return pr.url


# ------------------------------------------------------------------- reading


def _plain(text: str | None) -> str:
    text = records.BLOCK.sub("", text or "")
    return AUDIT_FOOTER_PATTERN.sub("", text).strip()


def _date(value: object) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        return None


async def load(cfg: TeamConfig, adapter: TrackerAdapter, handle: str) -> list[Decision]:
    """Every decision `handle` may see (ADR-0006), read live: items, then merged files."""
    out: list[Decision] = []
    for task in await adapter.list_tasks(cfg.scope, include_closed=True):
        if records.record_type(task, cfg) is not RecordType.DECISION:
            continue
        if not cfg.belongs(handle, task.ref.source):
            continue
        block = records.read_block(task.description)
        out.append(
            Decision(
                title=task.title,
                text=_plain(task.description),
                where=task.ref.label,
                url=task.url,
                source=task.ref.source,
                decided=_date(block.get("decided")),
                about=str(block.get("about") or ""),
                current=task.status not in CLOSED_STATUSES,
            )
        )
    if not isinstance(adapter, RepoReader):
        return out
    sources: list[str | None] = list(cfg.sources) if cfg.multi else [None]
    for source in sources:
        project = project_of(cfg, source)
        if not project or not cfg.belongs(handle, source):
            continue
        paths = [
            p for p in await adapter.list_files(project, DIR) if _FILE.match(p.rsplit("/", 1)[-1])
        ]
        for path in sorted(paths, reverse=True)[:MAX_FILES]:
            raw = await adapter.read_file(project, path)
            if raw is None or len(raw) > MAX_FILE:
                continue
            head, _, rest = raw.partition("\n")
            block = records.read_block(raw)
            out.append(
                Decision(
                    title=head.lstrip("# ").strip(),
                    text=_plain(rest),
                    where=path,
                    source=source,
                    decided=_date(block.get("decided")),
                    about=str(block.get("about") or ""),
                )
            )
    return out


def _terms(text: str) -> set[str]:
    skip = {w for ws in i18n.words_by_language("stopwords").values() for w in ws}
    skip |= set(i18n.words("decision_noise"))
    return {w for w in (x.casefold() for x in _WORD.findall(text)) if len(w) > 2 and w not in skip}


def _same(a: str, b: str) -> bool:
    """Equal, or one word with different endings ("export" / "exports", "Rechnung(en)")."""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return len(short) >= 5 and long.startswith(short)


def search(query: str, decisions: list[Decision], limit: int = MAX_ANSWERS) -> list[Decision]:
    """Decisions that share the question's words, best match first."""
    terms, labels = _terms(query), {x.lower() for x in _LABEL.findall(query)}
    scored: list[tuple[int, Decision]] = []
    for d in decisions:
        title, text = _terms(d.title), _terms(d.text)
        score = sum(
            2 if any(_same(q, w) for w in title) else 1 if any(_same(q, w) for w in text) else 0
            for q in terms
        )
        if labels & {d.where.lower(), d.about.lower()}:
            score += 4
        if score:
            scored.append((score, d))
    if not scored:
        return []
    best = max(s for s, _ in scored)
    scored = [(s, d) for s, d in scored if s * 2 >= best]
    scored.sort(key=lambda x: (x[0], x[1].current, x[1].decided or date.min), reverse=True)
    return [d for _, d in scored[:limit]]


def answer(found: list[Decision], lang: str) -> str:
    """The recorded words, when, and where; never a paraphrase."""
    t = i18n.texts("decision", lang)
    parts = []
    for d in found:
        when = i18n.friendly_date(d.decided, lang) if d.decided else t["no_date"]
        head = f"🧭 {d.where} · {when}" + ("" if d.current else f" · {t['closed']}")
        body = d.text if len(d.text) <= 600 else d.text[:599].rstrip() + "…"
        parts.append("\n".join(x for x in (head, body or d.title, d.url) if x))
    return "\n\n".join(parts)


def recent(decisions: list[Decision], since: date) -> list[Decision]:
    out = [d for d in decisions if d.current and d.decided is not None and d.decided >= since]
    return sorted(out, key=lambda d: (d.decided or date.min, d.where), reverse=True)

"""Google Sheets as a tracker: a shared task sheet everyone can see and edit.

The sheet is read like an .xlsx file (same columns, statuses, dates and
"never fails silently" coverage report, see `spreadsheet.py`), but live over
the Sheets API v4. With `project.allow_writes: true` the agent also writes back:

* **Fields** (status, due date, owner, estimate) are written into the task's
  own row, only in the mapped columns, after the usual permission tiers. The
  row is found again by its ID right before writing, so sorting or inserting
  rows in between is harmless.
* **Notes** (how-tos, "I asked Sam", status notes from chat) go to a separate
  tab the agent owns, `agent-pm notes` by default, one row per note:
  Task · When (UTC) · Who · Note · Audit. The tab is created on the first note.
  Your task tab never gets free text from the agent.

```yaml
project:
  tracker: google-sheets
  repo: team                      # a name for this sheet, used in task references
  allow_writes: true              # optional; without it the agent only reads
  tracker_options:
    spreadsheet_id: https://docs.google.com/spreadsheets/d/1AbC.../edit   # or just the id
    sheet: Tasks                  # default: first tab
    columns: {id: ID, title: Task, status: Status, due: Due, owner: Owner}
```

Access goes through a Google Cloud **service account**: put its JSON key (the
file path, or the JSON itself) into `AGENT_PM_GOOGLE_SERVICE_ACCOUNT` and share
the sheet with the account's e-mail address (Viewer to read, Editor to write).
Nothing else in Google Drive is visible to it.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import Field, field_validator, model_validator

from agentic_pm.adapters.base import (
    CLOSED_STATUSES,
    AuditMeta,
    Comment,
    ReadOnlyAdapterError,
    Task,
    TaskNotFoundError,
    TaskPatch,
    TaskRef,
    TaskStatus,
)
from agentic_pm.adapters.catalog import load_catalog
from agentic_pm.adapters.coverage import CoverageReport
from agentic_pm.adapters.spreadsheet import TableAdapter, TableOptions, _Row, _SourceProblem
from agentic_pm.audit import render_audit_footer

SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPE_WRITE = "https://www.googleapis.com/auth/spreadsheets"
SCOPE_READ = "https://www.googleapis.com/auth/spreadsheets.readonly"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
ENV_KEY = "AGENT_PM_GOOGLE_SERVICE_ACCOUNT"
NOTES_HEADERS = ["Task", "When (UTC)", "Who", "Note", "Audit"]
MAX_CELL = 49_000  # Google's limit is 50,000 characters per cell

_SHEETS_EPOCH = datetime(1899, 12, 30)
_ID = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_URL_ID = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]{20,128})")
# Words written into the Status column when the sheet has no spelling of its own yet.
_FALLBACK_STATUS = {
    TaskStatus.OPEN: "open",
    TaskStatus.IN_PROGRESS: "in progress",
    TaskStatus.IN_REVIEW: "review",
    TaskStatus.BLOCKED: "blocked",
    TaskStatus.DONE: "done",
    TaskStatus.CLOSED: "cancelled",
}


class GoogleSheetsError(RuntimeError):
    pass


class GoogleSheetsOptions(TableOptions):
    spreadsheet_id: str = Field(
        description="The sheet's id, or its full https://docs.google.com/spreadsheets/d/… URL"
    )
    sheet: str | None = Field(default=None, description="Tab with the tasks; default: first tab")
    notes_sheet: str = Field(
        default="agent-pm notes",
        min_length=1,
        max_length=100,
        description="Tab the agent owns for notes and how-tos; created on the first note",
    )
    cache_seconds: int = Field(
        default=30, ge=0, le=3600, description="How long one read of the sheet is reused"
    )

    @field_validator("spreadsheet_id")
    @classmethod
    def _extract_id(cls, v: str) -> str:
        v = v.strip()
        if m := _URL_ID.search(v):
            return m.group(1)
        if not _ID.match(v):
            raise ValueError(
                "must be the sheet's id (the long part after /d/ in its URL) or the full URL"
            )
        return v

    @model_validator(mode="after")
    def _notes_apart(self) -> GoogleSheetsOptions:
        if self.sheet is not None and self.sheet == self.notes_sheet:
            raise ValueError("notes_sheet must be a different tab than sheet")
        return self


def load_service_account(value: str) -> dict[str, Any]:
    """The service-account key from AGENT_PM_GOOGLE_SERVICE_ACCOUNT: a file path or JSON."""
    value = value.strip()
    if not value:
        raise GoogleSheetsError(f"{ENV_KEY} is empty")
    try:
        text = value if value.startswith("{") else Path(value).expanduser().read_text("utf-8")
    except OSError as e:
        raise GoogleSheetsError(f"{ENV_KEY}: can't read the key file ({e.strerror})") from e
    try:
        info = json.loads(text)
    except ValueError as e:
        raise GoogleSheetsError(f"{ENV_KEY}: the key isn't valid JSON") from e
    if not isinstance(info, dict) or info.get("type") != "service_account":
        raise GoogleSheetsError(f"{ENV_KEY}: expected a service-account key (type service_account)")
    for key in ("client_email", "private_key"):
        if not info.get(key):
            raise GoogleSheetsError(f"{ENV_KEY}: the key has no {key}")
    token_uri = info.get("token_uri") or DEFAULT_TOKEN_URI
    if not str(token_uri).startswith("https://"):
        raise GoogleSheetsError(f"{ENV_KEY}: token_uri must be an https:// URL")
    info["token_uri"] = token_uri
    return info


class ServiceAccountAuth:
    """OAuth access tokens for a service account (JWT bearer grant, RFC 7523)."""

    def __init__(
        self,
        info: Mapping[str, Any],
        scope: str,
        client: httpx.AsyncClient,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.email = str(info["client_email"])
        self._key = str(info["private_key"])
        self._key_id = info.get("private_key_id")
        self._token_uri = str(info.get("token_uri") or DEFAULT_TOKEN_URI)
        self._scope = scope
        self._client = client
        self._clock = clock
        self._token: tuple[str, float] | None = None

    def invalidate(self) -> None:
        self._token = None

    async def token(self) -> str:
        now = self._clock()
        if self._token and self._token[1] - 60 > now:
            return self._token[0]
        import jwt

        claims = {
            "iss": self.email,
            "scope": self._scope,
            "aud": self._token_uri,
            "iat": int(now),
            "exp": int(now) + 3600,
        }
        headers = {"kid": str(self._key_id)} if self._key_id else None
        try:
            assertion = jwt.encode(claims, self._key, algorithm="RS256", headers=headers)
        except (ValueError, TypeError, jwt.PyJWTError) as e:
            raise GoogleSheetsError(f"the service-account private key can't sign: {e}") from e
        try:
            r = await self._client.post(
                self._token_uri,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
            )
        except httpx.HTTPError as e:
            raise GoogleSheetsError(f"Google sign-in failed: {e}") from e
        if r.status_code >= 400:
            raise GoogleSheetsError(
                f"Google sign-in for {self.email} was refused (HTTP {r.status_code}); "
                "check that the key is current and the Sheets API is enabled"
            )
        body = r.json()
        token = str(body.get("access_token") or "")
        if not token:
            raise GoogleSheetsError("Google sign-in returned no access token")
        self._token = (token, now + float(body.get("expires_in") or 3600))
        return token


class _AccessDenied(GoogleSheetsError):
    pass


class _NotFound(GoogleSheetsError):
    pass


def column_letter(index: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    out = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        out = chr(65 + rem) + out
    return out


def quote_tab(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def _safe_text(value: str) -> str:
    """Keep text as text: a leading = + - @ would make Sheets read it as a formula."""
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


@dataclass
class _Snapshot:
    at: float
    report: CoverageReport
    rows: dict[str, _Row] = field(default_factory=dict)
    row_numbers: dict[str, int] = field(default_factory=dict)
    columns: dict[str, int] = field(default_factory=dict)  # header → 0-based column
    tab: str | None = None
    notes_tab_exists: bool = False
    comments: dict[str, list[Comment]] = field(default_factory=dict)
    status_words: dict[TaskStatus, Counter[str]] = field(default_factory=dict)


class GoogleSheetsAdapter(TableAdapter):
    name = "google-sheets"

    def __init__(
        self,
        instance: str,
        options: GoogleSheetsOptions,
        service_account: Mapping[str, Any],
        *,
        allow_writes: bool = False,
        signing_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(instance, options)
        self.options: GoogleSheetsOptions = options
        self.capabilities = load_catalog()["google-sheets"].capabilities(writes=allow_writes)
        self.signing_key = signing_key
        self._client = httpx.AsyncClient(
            timeout=30.0, transport=transport, headers={"User-Agent": "agentic-pm"}
        )
        self.auth = ServiceAccountAuth(
            service_account, SCOPE_WRITE if allow_writes else SCOPE_READ, self._client
        )
        self._clock = clock
        self._snap: _Snapshot | None = None

    @property
    def _base(self) -> str:
        return f"{SHEETS_API}/{self.options.spreadsheet_id}"

    # ------------------------------------------------------------------ HTTP

    async def _api(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        for attempt in (1, 2):
            headers = {"Authorization": f"Bearer {await self.auth.token()}"}
            try:
                r = await self._client.request(
                    method, url, params=params, json=json_body, headers=headers
                )
            except httpx.HTTPError as e:
                raise GoogleSheetsError(f"Google Sheets request failed: {e}") from e
            if r.status_code == 401 and attempt == 1:
                self.auth.invalidate()  # token revoked or expired early: sign in again once
                continue
            if r.status_code == 403:
                raise _AccessDenied(
                    f"no access to the sheet; share it with {self.auth.email} "
                    "(Editor if the agent should write)"
                )
            if r.status_code == 404:
                raise _NotFound(f"spreadsheet {self.options.spreadsheet_id} not found")
            if r.status_code >= 400:
                raise GoogleSheetsError(f"Google Sheets: HTTP {r.status_code}")
            return r.json() if r.content else {}
        raise GoogleSheetsError("Google Sheets: still unauthorised after signing in again")

    # --------------------------------------------------------------- reading

    async def _snapshot(self, *, fresh: bool = False) -> _Snapshot:
        now = self._clock()
        snap = self._snap
        if not fresh and snap and now - snap.at < self.options.cache_seconds:
            self.last_coverage = snap.report
            return snap
        snap = await self._read(now)
        self._snap = snap
        self.last_coverage = snap.report
        return snap

    async def _read(self, now: float) -> _Snapshot:
        sid = self.options.spreadsheet_id
        report = CoverageReport(source=f"{self.instance} (Google Sheets)")
        snap = _Snapshot(at=now, report=report)
        try:
            meta = await self._api(
                "GET", self._base, params={"fields": "sheets.properties(sheetId,title)"}
            )
            titles = [s["properties"]["title"] for s in meta.get("sheets") or []]
            tab = self.options.sheet or (titles[0] if titles else "")
            if tab not in titles:
                report.add(
                    "SHEET_NOT_FOUND",
                    sid,
                    f"Sheet '{tab}' not found. Sheets: {', '.join(titles)}",
                    sheet=tab,
                    sheets=", ".join(titles),
                )
                return snap
            snap.tab = tab
            snap.notes_tab_exists = self.options.notes_sheet in titles
            ranges = [quote_tab(tab)]
            if snap.notes_tab_exists and self.options.notes_sheet != tab:
                ranges.append(quote_tab(self.options.notes_sheet))
            data = await self._api(
                "GET",
                f"{self._base}/values:batchGet",
                params={
                    "ranges": ranges,
                    "valueRenderOption": "UNFORMATTED_VALUE",
                    "dateTimeRenderOption": "SERIAL_NUMBER",
                    "majorDimension": "ROWS",
                },
            )
        except _AccessDenied as e:
            report.add("SOURCE_ACCESS_DENIED", sid, str(e), account=self.auth.email)
            return snap
        except _NotFound:
            report.add("SOURCE_NOT_FOUND", sid, f"Spreadsheet not found: {sid}", path=sid)
            return snap
        except (GoogleSheetsError, KeyError, TypeError, ValueError) as e:
            report.add("SOURCE_READ_ERROR", sid, f"Could not read the sheet: {e}", error=e)
            return snap

        value_ranges = data.get("valueRanges") or []
        task_values = (value_ranges[0].get("values") if value_ranges else None) or []
        try:
            self._parse_tasks(snap, tab, task_values)
        except _SourceProblem:
            snap.rows, snap.row_numbers = {}, {}
            return snap
        if len(value_ranges) > 1:
            snap.comments = self._parse_notes(value_ranges[1].get("values") or [])
        return snap

    def _parse_tasks(self, snap: _Snapshot, tab: str, values: list[list[Any]]) -> None:
        hr = self.options.header_row
        header = values[hr - 1] if len(values) >= hr else []
        headers = [self._text(h) for h in header]
        self._check_headers(headers, f"{tab}!row {hr}", snap.report)
        for i, h in enumerate(headers):
            if h and h not in snap.columns:
                snap.columns[h] = i
        status_col = self.options.columns.status
        for idx, raw in enumerate(values[hr:], start=hr + 1):
            row = {h: (raw[i] if i < len(raw) else None) for h, i in snap.columns.items()}
            location = f"{tab}!row {idx}"
            self._handle_row(location, row, {}, snap.rows, snap.report)
            task_id = self._text(row.get(self.options.columns.id))
            loaded = snap.rows.get(task_id)
            if loaded is not None and loaded.location == location:
                snap.row_numbers[task_id] = idx
                word = self._text(row.get(status_col))
                snap.status_words.setdefault(loaded.task.status, Counter())[word] += 1
        self._check_dependencies(snap.rows, snap.report)

    def _parse_notes(self, values: list[list[Any]]) -> dict[str, list[Comment]]:
        out: dict[str, list[Comment]] = {}
        for raw in values[1:]:  # first row: headers
            cells = [*raw, "", "", "", "", ""][:5]
            task_id, _when, who, note, audit = (self._text(c) for c in cells)
            created = self._timestamp(cells[1])
            if not task_id or not (note or audit) or created is None:
                continue
            body = f"{note}\n\n{audit}" if audit else note
            out.setdefault(task_id, []).append(
                Comment(author=who or "unknown", body=body, created_at=created)
            )
        return out

    @staticmethod
    def _timestamp(v: Any) -> datetime | None:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return (_SHEETS_EPOCH + timedelta(days=float(v))).replace(tzinfo=UTC)
        try:
            parsed = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    def _date(self, v: Any) -> date | None:  # type: ignore[override]
        # Date cells arrive as serial numbers (days since 1899-12-30), like in Excel.
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if 20_000 <= v <= 80_000:  # 1954 … 2119; anything else isn't a plausible due date
                return (_SHEETS_EPOCH + timedelta(days=int(v))).date()
            return None
        return TableAdapter._date(v)

    async def _rows(self) -> dict[str, _Row]:
        return (await self._snapshot()).rows

    def _with_comments(self, task: Task, snap: _Snapshot) -> Task:
        task = task.model_copy(deep=True)
        task.comments = list(snap.comments.get(task.ref.id, []))
        return task

    async def list_tasks(self, project: str, *, include_closed: bool = False) -> list[Task]:
        snap = await self._snapshot()
        if project != self.instance:
            return []
        return [
            self._with_comments(r.task, snap)
            for r in snap.rows.values()
            if include_closed or r.task.status not in CLOSED_STATUSES
        ]

    async def get_task(self, ref: TaskRef) -> Task:
        self._own(ref)
        snap = await self._snapshot()
        row = snap.rows.get(ref.id)
        if row is None:
            raise TaskNotFoundError(str(ref))
        return self._with_comments(row.task, snap)

    # --------------------------------------------------------------- writing

    def _require_writes(self) -> None:
        if not self.capabilities.writes:
            raise ReadOnlyAdapterError(
                "writes are disabled for this project (set project.allow_writes: true)"
            )

    def _own(self, ref: TaskRef) -> None:
        if (ref.tracker, ref.project) != (self.name, self.instance):
            raise TaskNotFoundError(str(ref))

    def _status_word(self, status: TaskStatus, snap: _Snapshot) -> str:
        """The spelling this sheet already uses for `status`, so dropdowns keep working."""
        used = snap.status_words.get(status)
        if used:
            return used.most_common(1)[0][0]
        configured = self.options.status_map.get(status)
        return configured[0] if configured else _FALLBACK_STATUS[status]

    def _column(self, key: str, snap: _Snapshot) -> int:
        name = getattr(self.options.columns, key)
        if not name or name not in snap.columns:
            raise GoogleSheetsError(
                f"can't write {key}: the sheet has no '{name or key}' column "
                f"(map it under tracker_options.columns.{key})"
            )
        return snap.columns[name]

    async def update_fields(self, ref: TaskRef, patch: TaskPatch, meta: AuditMeta) -> Task:
        """Write changed fields into the task's row, then leave an audited note.

        Labels have no column in a sheet and are ignored.
        """
        self._require_writes()
        self._own(ref)
        snap = await self._snapshot(fresh=True)  # the row may have moved since the last read
        if snap.report.has_errors or snap.tab is None:
            raise GoogleSheetsError("the sheet can't be read right now; nothing was changed")
        row = snap.rows.get(ref.id)
        number = snap.row_numbers.get(ref.id)
        if row is None or number is None:
            raise TaskNotFoundError(str(ref))
        before = row.task
        cells: list[tuple[int, str | float]] = []
        changes: list[str] = []

        if patch.status is not None and patch.status != before.status:
            word = self._status_word(patch.status, snap)
            cells.append((self._column("status", snap), _safe_text(word)))
            changes.append(f"status {before.status.value} → {patch.status.value}")
        if patch.due is not None and patch.due != before.due:
            cells.append((self._column("due", snap), patch.due.isoformat()))
            changes.append(f"due {before.due or '-'} → {patch.due}")
        if patch.assignees is not None and sorted(patch.assignees) != sorted(before.assignees):
            cells.append((self._column("owner", snap), _safe_text(", ".join(patch.assignees))))
            changes.append(
                f"owner {', '.join(before.assignees) or '-'} → {', '.join(patch.assignees) or '-'}"
            )
        if patch.estimate_hours is not None and patch.estimate_hours != before.estimate_hours:
            amount = patch.estimate_hours / (8 if self.options.estimate_unit == "days" else 1)
            value: float = int(amount) if amount == int(amount) else round(amount, 2)
            cells.append((self._column("estimate", snap), value))
            changes.append(f"estimate → {value} {self.options.estimate_unit}")

        if cells:
            await self._api(
                "POST",
                f"{self._base}/values:batchUpdate",
                json_body={
                    # USER_ENTERED turns 2026-11-20 into a real date cell; text that could
                    # start a formula is guarded by _safe_text.
                    "valueInputOption": "USER_ENTERED",
                    "data": [
                        {
                            "range": f"{quote_tab(snap.tab)}!{column_letter(col)}{number}",
                            "values": [[value]],
                        }
                        for col, value in cells
                    ],
                },
            )
            self._snap = None
            summary = "Updated by agent-pm: " + "; ".join(changes) + f".\n\n_{meta.reason}_"
            await self.add_comment(ref, summary, meta)
        return await self.get_task(ref)

    async def add_comment(self, ref: TaskRef, markdown: str, meta: AuditMeta) -> None:
        """Append one row to the agent's notes tab (created on first use)."""
        self._require_writes()
        self._own(ref)
        snap = await self._snapshot()
        if snap.report.has_errors:
            raise GoogleSheetsError("the sheet can't be read right now; the note wasn't added")
        if ref.id not in snap.rows:
            raise TaskNotFoundError(str(ref))
        notes = self.options.notes_sheet
        if not snap.notes_tab_exists:
            await self._create_notes_tab()
        footer = render_audit_footer(meta, signing_key=self.signing_key)
        when = datetime.now(UTC).replace(microsecond=0).isoformat()
        text = markdown if len(markdown) <= MAX_CELL else markdown[:MAX_CELL] + " …"
        await self._api(
            "POST",
            f"{self._base}/values/{quote(quote_tab(notes) + '!A1', safe='')}:append",
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            json_body={"values": [[ref.id, when, self.auth.email, text, footer]]},
        )
        self._snap = None

    async def _create_notes_tab(self) -> None:
        notes = self.options.notes_sheet
        try:
            await self._api(
                "POST",
                f"{self._base}:batchUpdate",
                json_body={"requests": [{"addSheet": {"properties": {"title": notes}}}]},
            )
        except (_AccessDenied, _NotFound):
            raise
        except GoogleSheetsError:
            # Someone (or another agent run) may have created it a moment ago.
            snap = await self._snapshot(fresh=True)
            if not snap.notes_tab_exists:
                raise
            return
        await self._api(
            "PUT",
            f"{self._base}/values/{quote(quote_tab(notes) + '!A1:E1', safe='')}",
            params={"valueInputOption": "RAW"},
            json_body={"values": [NOTES_HEADERS]},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

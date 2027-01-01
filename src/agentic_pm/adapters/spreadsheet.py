"""Spreadsheet adapter (.xlsx / .csv), read-only: the zero-setup onboarding wedge.

A freelancer or small team keeps working in their own task sheet; agentic-pm
reads it on every run and gives the same dependency alerts and briefs as for
GitHub or OpenProject. Configured via `project.tracker_options`:

```yaml
project:
  tracker: spreadsheet
  repo: ops_sheet                 # name of this sheet, used in task references
  tracker_options:
    path: data/client-projects.xlsx   # relative to where agent-pm runs
    sheet: Tasks                      # .xlsx only; default: first sheet
    columns: {id: ID, title: Task, status: Status, due: Due, owner: Owner,
              depends_on: Depends On, estimate: Estimate}
    status_map: {in_progress: [doing], done: [shipped]}   # extends the defaults
```

Never fails silently. Every row or value it can't use is recorded with its
exact location in a `CoverageReport` (`last_coverage`), which briefs show:

1. No row-number fallbacks: rows without an ID, or with a duplicate ID, are
   skipped and reported; IDs are never invented.
2. Trailing blank rows (every mapped column empty) are ignored quietly.
3. .xlsx is read with `read_only=True, data_only=True` (cached formula
   results); formulas without a cached value are reported, not read as empty.
4. CSV is read as `utf-8-sig`, so Excel's byte-order mark can't hide the
   first header.
5. `Depends On`: `T-12` means this sheet. `eng#42` or `eng:milestone/v2.0`
   is a seam to another source in team.yaml (ADR-0006). A raw link like
   `github:acme/api#42` can't be followed from the sheet and is reported.

Unknown statuses skip the row (a wrong guess could hide or invent a risk).
Unparseable dates and estimates keep the task and report the value.
"""

from __future__ import annotations

import csv
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agentic_pm.adapters._text import HOURS_PER, format_hours
from agentic_pm.adapters.base import (
    CLOSED_STATUSES,
    AuditMeta,
    Comment,
    Edge,
    EventHandler,
    NewTask,
    ReadOnlyAdapterError,
    RecordType,
    Task,
    TaskNotFoundError,
    TaskPatch,
    TaskRef,
    TaskStatus,
    Unsubscribe,
)
from agentic_pm.adapters.catalog import Capabilities, load_catalog
from agentic_pm.adapters.coverage import CoverageReport
from agentic_pm.audit import render_audit_footer


def default_status_map() -> dict[TaskStatus, list[str]]:
    """Status words from every language file (lexicon status_*), e.g. 'erledigt' → done."""
    from agentic_pm import i18n

    return {status: list(i18n.words(f"status_{status.value}")) for status in TaskStatus}


_DEP_SPLIT = re.compile(r"[,;\n]+")
# A seam to another source in team.yaml (ADR-0006): eng#142, eng:milestone/v2.0, eng:label/launch
_SEAM = re.compile(r"^[a-z][a-z0-9_-]*(?:#[\w.-]+|:(?:milestone|label)/\S.*)$")
_OWNER_SPLIT = re.compile(r"\s*[,;/&]\s*")
_QUALIFIED = re.compile(r"^([a-z0-9_-]+):(.+)$")
_EST = re.compile(r"^\s*([\d.]+)\s*([hdw])?\s*$", re.I)
_DE_DATE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")


class SpreadsheetColumns(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = "ID"
    title: str = "Task"
    status: str = "Status"
    due: str | None = "Due"
    owner: str | None = "Owner"
    depends_on: str | None = "Depends On"
    estimate: str | None = None
    notes: str | None = None

    def optional(self) -> dict[str, str]:
        return {
            k: v
            for k in ("due", "owner", "depends_on", "estimate", "notes")
            if (v := getattr(self, k))
        }

    def mapped(self) -> list[str]:
        return [self.id, self.title, self.status, *self.optional().values()]


class TableOptions(BaseModel):
    """Column mapping shared by every sheet-like source (files, Google Sheets)."""

    model_config = ConfigDict(extra="forbid")

    header_row: int = Field(default=1, ge=1, le=50)
    columns: SpreadsheetColumns = SpreadsheetColumns()
    status_map: dict[TaskStatus, list[str]] = Field(
        default_factory=dict, description="Extra spellings per status; extends the defaults"
    )
    estimate_unit: Literal["hours", "days"] = "hours"


class SpreadsheetOptions(TableOptions):
    path: str
    sheet: str | None = None


class _Row(BaseModel):
    task: Task
    depends_on: list[TaskRef]
    location: str


class TableAdapter:
    """Shared parsing and read side for sheet-like sources: one row is one task.

    Subclasses provide the rows (`_rows`); everything about columns, statuses,
    dates, estimates and dependencies, and the coverage report, lives here.
    """

    name: str
    capabilities: Capabilities

    def __init__(self, instance: str, options: TableOptions) -> None:
        self.instance = instance  # project.repo: names this sheet in task references
        self.options = options
        self._status: dict[str, TaskStatus] = {}
        for status, words in default_status_map().items():
            for w in words:
                self._status[w.lower()] = status
        for status, words in options.status_map.items():
            for w in words:
                self._status[w.strip().lower()] = status
        self.last_coverage: CoverageReport | None = None
        self._handlers: list[EventHandler] = []

    async def _rows(self) -> dict[str, _Row]:
        raise NotImplementedError

    def _check_headers(self, headers: list[str], location: str, report: CoverageReport) -> None:
        present = {h for h in headers if h}
        cols = self.options.columns
        missing = [c for c in (cols.id, cols.title, cols.status) if c not in present]
        if missing:
            report.add(
                "MISSING_COLUMNS",
                location,
                f"Required column(s) not found: {', '.join(missing)}. "
                f"Found: {', '.join(sorted(present)) or 'nothing'}",
                missing=", ".join(missing),
                found=", ".join(sorted(present)) or "-",
            )
            raise _SourceProblem
        for key, name in cols.optional().items():
            if name not in present:
                report.add(
                    "COLUMN_NOT_FOUND",
                    location,
                    f"Column '{name}' ({key}) isn't in the sheet, so {key} is ignored. "
                    f"Set columns.{key}: null if you don't track it.",
                    column=name,
                    key=key,
                )
        seen: set[str] = set()
        for h in headers:
            if h and h in seen:
                report.add(
                    "DUPLICATE_HEADER",
                    location,
                    f"Column '{h}' appears twice; first one used",
                    column=h,
                )
            seen.add(h)

    def _check_dependencies(self, rows: dict[str, _Row], report: CoverageReport) -> None:
        for row in rows.values():
            for dep in row.depends_on:
                local = dep.tracker == self.name and dep.project == self.instance
                if local and dep.id not in rows:
                    report.add(
                        "DANGLING_DEPENDENCY",
                        row.location,
                        f"'{row.task.ref.id}' depends on '{dep.id}', which isn't in the sheet "
                        "(or was skipped above)",
                        row.task.ref.id,
                        id=row.task.ref.id,
                        dep=dep.id,
                    )
                elif not local:
                    report.add(
                        "EXTERNAL_DEPENDENCY",
                        row.location,
                        f"'{row.task.ref.id}' depends on {dep}, which can't be checked from "
                        "this sheet; list that tracker under sources: and write e.g. eng#42",
                        row.task.ref.id,
                        id=row.task.ref.id,
                        dep=dep,
                    )

    # ------------------------------------------------------------- one row

    @staticmethod
    def _empty(v: Any) -> bool:
        return v is None or (isinstance(v, str) and not v.strip())

    @staticmethod
    def _text(v: Any) -> str:
        return "" if v is None else str(v).strip()

    def _handle_row(
        self,
        location: str,
        values: dict[str, Any],
        formulas: dict[str, Any],
        rows: dict[str, _Row],
        report: CoverageReport,
    ) -> None:
        cols = self.options.columns
        has_formula = any(
            isinstance(formulas.get(c), str) and str(formulas.get(c)).startswith("=")
            for c in cols.mapped()
        )
        if all(self._empty(values.get(c)) for c in cols.mapped()) and not has_formula:
            return  # trailing / spacer row: ignored quietly
        report.rows_scanned += 1

        for col in cols.mapped():
            f = formulas.get(col)
            if self._empty(values.get(col)) and isinstance(f, str) and f.startswith("="):
                report.add(
                    "FORMULA_WITHOUT_VALUE",
                    location,
                    f"'{col}' has a formula ({f}) without a calculated value; open and save the "
                    "file in Excel or LibreOffice so the result is stored",
                    self._text(values.get(cols.id)) or None,
                    column=col,
                    formula=f,
                )

        task_id = self._text(values.get(cols.id))
        if not task_id:
            report.add("MISSING_TASK_ID", location, "Row has content but no ID; skipped")
            return
        if task_id in rows:
            report.add(
                "DUPLICATE_TASK_ID",
                location,
                f"ID '{task_id}' already used at {rows[task_id].location}; this row skipped",
                task_id,
                id=task_id,
                first=rows[task_id].location,
            )
            return
        title = self._text(values.get(cols.title))
        if not title:
            report.add(
                "MISSING_TITLE", location, f"'{task_id}' has no title; skipped", task_id, id=task_id
            )
            return
        raw_status = self._text(values.get(cols.status))
        if not raw_status:
            report.add(
                "MISSING_STATUS",
                location,
                f"'{task_id}' has no status; skipped",
                task_id,
                id=task_id,
            )
            return
        status = self._status.get(raw_status.lower())
        if status is None:
            report.add(
                "UNKNOWN_STATUS",
                location,
                f"'{task_id}' has status '{raw_status}', which isn't mapped; skipped. "
                "Add it to status_map.",
                task_id,
                id=task_id,
                status=raw_status,
            )
            return

        due = None
        if cols.due and not self._empty(values.get(cols.due)):
            due = self._date(values.get(cols.due))
            if due is None:
                report.add(
                    "INVALID_DUE_DATE",
                    location,
                    f"'{task_id}' has due date '{values.get(cols.due)}', which isn't a date "
                    "(use YYYY-MM-DD, DD.MM.YYYY or a date cell); loaded without a deadline",
                    task_id,
                    id=task_id,
                    value=values.get(cols.due),
                )
        estimate = None
        if cols.estimate and not self._empty(values.get(cols.estimate)):
            estimate = self._estimate(values.get(cols.estimate))
            if estimate is None:
                report.add(
                    "INVALID_ESTIMATE",
                    location,
                    f"'{task_id}' has estimate '{values.get(cols.estimate)}', which isn't a "
                    "number or 4h/2d/1w; loaded without an estimate",
                    task_id,
                    id=task_id,
                    value=values.get(cols.estimate),
                )
        notes = self._text(values.get(cols.notes)) if cols.notes else ""
        owners: list[str] = []
        if cols.owner:
            owners = [o for o in _OWNER_SPLIT.split(self._text(values.get(cols.owner))) if o]
        deps: list[TaskRef] = []
        seams: list[str] = []
        if cols.depends_on:
            for token in _DEP_SPLIT.split(self._text(values.get(cols.depends_on))):
                token = token.strip()
                if not token:
                    continue
                if _SEAM.match(token) and not token.startswith(f"{self.instance}#"):
                    seams.append(token)
                    continue
                ref = self._dep_ref(token)
                if ref is None:
                    report.add(
                        "BAD_REFERENCE",
                        location,
                        f"'{task_id}' depends on '{token}', which isn't an ID from this sheet "
                        "or a reference like github:owner/repo#42; ignored",
                        task_id,
                        id=task_id,
                        ref=token,
                    )
                else:
                    deps.append(ref)

        rows[task_id] = _Row(
            task=Task(
                ref=TaskRef(tracker=self.name, project=self.instance, id=task_id),
                title=title,
                status=status,
                assignees=owners,
                due=due,
                estimate_hours=estimate,
                description=notes or None,
                waits_for=seams,
            ),
            depends_on=deps,
            location=location,
        )
        report.tasks_loaded += 1

    def _dep_ref(self, token: str) -> TaskRef | None:
        m = _QUALIFIED.match(token)
        if not m:
            return TaskRef(tracker=self.name, project=self.instance, id=token)
        prefix, rest = m.group(1), m.group(2).strip()
        if prefix == self.instance:
            return TaskRef(tracker=self.name, project=self.instance, id=rest)
        if "#" in rest:
            project, _, tid = rest.rpartition("#")
            if project and tid:
                return TaskRef(tracker=prefix, project=project, id=tid)
        return None

    @staticmethod
    def _date(v: Any) -> date | None:
        if isinstance(v, datetime):
            return v.date()
        if isinstance(v, date):
            return v
        text = str(v).strip()
        for parse in (date.fromisoformat, lambda t: datetime.fromisoformat(t).date()):
            try:
                return parse(text)
            except ValueError:
                pass
        if m := _DE_DATE.match(text):  # 13.11.2026 is unambiguous; 11/12/2026 is not
            try:
                return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                return None
        return None

    def _estimate(self, v: Any) -> float | None:
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            hours = float(v) * (8 if self.options.estimate_unit == "days" else 1)
            return hours if hours >= 0 else None
        m = _EST.match(str(v))
        if not m:
            return None
        num = float(m.group(1))
        unit = (m.group(2) or ("d" if self.options.estimate_unit == "days" else "h")).lower()
        return num * HOURS_PER[unit]

    # --------------------------------------------------------------- protocol

    async def list_tasks(self, project: str, *, include_closed: bool = False) -> list[Task]:
        rows = await self._rows()
        if project != self.instance:
            return []
        return [
            r.task.model_copy(deep=True)
            for r in rows.values()
            if include_closed or r.task.status not in CLOSED_STATUSES
        ]

    async def get_task(self, ref: TaskRef) -> Task:
        rows = await self._rows()
        row = rows.get(ref.id) if (ref.tracker, ref.project) == (self.name, self.instance) else None
        if row is None:
            raise TaskNotFoundError(str(ref))
        return row.task.model_copy(deep=True)

    async def list_dependencies(self, ref: TaskRef) -> list[Edge]:
        rows = await self._rows()
        if ref.id not in rows:
            raise TaskNotFoundError(str(ref))
        edges = [Edge(source=d, target=ref) for d in rows[ref.id].depends_on]
        edges += [
            Edge(source=ref, target=r.task.ref)
            for r in rows.values()
            if ref in r.depends_on and r.task.ref != ref
        ]
        return edges

    def subscribe(self, handler: EventHandler) -> Unsubscribe:
        # No change events from a sheet; the sheet is re-read on every run (#22 polling).
        self._handlers.append(handler)
        return lambda: self._handlers.remove(handler)


_MAX_XLSX_CELL = 32_767
_RECORD_HEADERS = [
    "ID",
    "Type",
    "Title",
    "Status",
    "Owner",
    "Due",
    "Estimate",
    "Milestone",
    "Depends On",
    "Labels",
    "Description",
    "Audit",
]
_NOTES_HEADERS = ["Task", "When (UTC)", "Who", "Note", "Audit"]
_DEP_HEADERS = ["Blocker", "Blocked", "Audit"]
_WRITE_STATUS: dict[TaskStatus, str] = {
    TaskStatus.OPEN: "open",
    TaskStatus.IN_PROGRESS: "in progress",
    TaskStatus.IN_REVIEW: "review",
    TaskStatus.BLOCKED: "blocked",
    TaskStatus.DONE: "done",
    TaskStatus.CLOSED: "cancelled",
}
_RECORD_DEST: dict[RecordType, tuple[str, str, str]] = {
    RecordType.PLAN_DRAFT: ("Plan draft", "plan-draft.csv", "PLAN"),
    RecordType.RISK: ("RAID", "raid.csv", "RISK"),
    RecordType.ASSUMPTION: ("RAID", "raid.csv", "ASM"),
    RecordType.ISSUE: ("RAID", "raid.csv", "ISS"),
    RecordType.DEPENDENCY: ("RAID", "raid.csv", "DEP"),
    RecordType.CHANGE_REQUEST: ("Changes", "changes.csv", "CHG"),
    RecordType.DECISION: ("Decisions", "decisions.csv", "DEC"),
    RecordType.LESSONS: ("Lessons", "lessons.csv", "LL"),
    RecordType.MILESTONE: ("Milestones", "milestones.csv", "MS"),
}
_NOTES_DEST = ("Notes", "notes.csv")
_DEPS_DEST = ("Dependencies", "dependencies.csv")


_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: str) -> str:
    """Text the agent writes into a CSV cell, never read as a formula by Excel or Calc
    (ticket and chat text is untrusted: `=HYPERLINK(…)` could leak data)."""
    return f"'{value}" if value.startswith(_FORMULA_START) else value


def _set_text(ws: Any, row: int, column: int, value: Any) -> None:
    """Write a cell; text stays text even if it starts with `=` (no formula injection)."""
    cell = ws.cell(row=row, column=column, value=value)
    if isinstance(value, str) and cell.data_type == "f":
        cell.data_type = "s"


def _atomic_write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".csv")
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)
            writer.writerows(rows)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _atomic_save_xlsx(wb: Any, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.stem}.", suffix=".xlsx")
    os.close(fd)
    try:
        wb.save(tmp)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _has_unpreservable_xlsx(wb: Any) -> bool:
    """True if openpyxl would drop charts, pivot tables, images or VBA macros on save,
    or formulas would lose their calculated values (openpyxl can't recalculate them, so
    the next read would find those cells empty)."""
    if getattr(wb, "vba_archive", None) is not None:
        return True
    if any(
        getattr(ws, "_charts", None) or getattr(ws, "_pivots", None) or getattr(ws, "_images", None)
        for ws in wb.worksheets
    ):
        return True
    return any(
        cell.data_type == "f" for ws in wb.worksheets for row in ws.iter_rows() for cell in row
    )


def _row_dict(headers: list[str], raw: list[str]) -> dict[str, str]:
    return {headers[i]: (raw[i] if i < len(raw) else "") for i in range(len(headers)) if headers[i]}


def _read_csv_table(path: Path) -> tuple[list[str], list[list[str]]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        headers = [h.strip() for h in next(reader, [])]
        data = [[str(c) for c in row] for row in reader]
    return headers, data


def _read_xlsx_table(ws: Any) -> tuple[list[str], list[list[str]]]:
    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter, None) or ()
    headers = ["" if c is None else str(c).strip() for c in header]
    data: list[list[str]] = []
    for raw in rows_iter:
        if all(c is None or (isinstance(c, str) and not c.strip()) for c in raw):
            continue
        data.append(["" if c is None else str(c) for c in raw])
    return headers, data


class SpreadsheetAdapter(TableAdapter):
    name = "spreadsheet"

    def __init__(
        self,
        instance: str,
        options: SpreadsheetOptions,
        *,
        allow_writes: bool = False,
        signing_key: str | bytes | None = None,
    ) -> None:
        super().__init__(instance, options)
        self.options: SpreadsheetOptions = options
        self.path = Path(options.path)
        self.capabilities = load_catalog()["spreadsheet"].capabilities(writes=allow_writes)
        self.signing_key = (
            signing_key if signing_key is not None else os.environ.get("AGENT_PM_SIGNING_KEY")
        )
        self.last_write_notice: str | None = None
        self._cache: (
            tuple[
                tuple[tuple[str, int, int], ...],
                dict[str, _Row],
                dict[str, str],
                list[Edge],
                CoverageReport,
            ]
            | None
        ) = None

    @property
    def companion_path(self) -> Path:
        return self.path.with_name(f"{self.path.stem}.agent-pm.xlsx")

    @property
    def backup_path(self) -> Path:
        return self.path.with_name(f"{self.path.stem}.backup{self.path.suffix}")

    async def _rows(self) -> dict[str, _Row]:
        return self._load()[0]

    # ---------------------------------------------------------------- loading

    def _watched_files(self) -> list[Path]:
        files = [self.path]
        if self.path.suffix.lower() == ".xlsx":
            files.append(self.companion_path)
        elif self.path.suffix.lower() == ".csv":
            names = {csv_name for _, csv_name, _ in _RECORD_DEST.values()}
            names |= {_NOTES_DEST[1], _DEPS_DEST[1]}
            files.extend(self.path.parent / n for n in sorted(names))
        return files

    def _file_key(self) -> tuple[tuple[str, int, int], ...]:
        out: list[tuple[str, int, int]] = []
        for p in self._watched_files():
            try:
                st = p.stat()
                out.append((p.name, st.st_mtime_ns, st.st_size))
            except OSError:
                out.append((p.name, -1, -1))
        return tuple(out)

    def _load(
        self,
    ) -> tuple[dict[str, _Row], dict[str, str], list[Edge], CoverageReport]:
        """Parse the file (cached until it or agent-owned sheets change on disk)."""
        key = self._file_key()
        if self._cache and self._cache[0] == key and key[0][1] != -1:
            _, rows, agent_locs, extra_edges, report = self._cache
        else:
            rows, agent_locs, extra_edges, report = self._parse()
            self._cache = (key, rows, agent_locs, extra_edges, report)
        self.last_coverage = report
        return rows, agent_locs, extra_edges, report

    def _parse(
        self,
    ) -> tuple[dict[str, _Row], dict[str, str], list[Edge], CoverageReport]:
        report = CoverageReport(source=f"{self.instance} ({self.path.name})")
        where = str(self.path)
        if not self.path.exists():
            report.add("SOURCE_NOT_FOUND", where, f"File not found: {self.path}", path=self.path)
            return {}, {}, [], report
        suffix = self.path.suffix.lower()
        if suffix not in (".csv", ".xlsx"):
            report.add(
                "UNSUPPORTED_FORMAT",
                where,
                f"'{suffix}' isn't supported; use .xlsx or .csv",
                suffix=suffix,
            )
            return {}, {}, [], report

        rows: dict[str, _Row] = {}
        agent_locs: dict[str, str] = {}
        extra_edges: list[Edge] = []
        try:
            source = self._csv_rows(report) if suffix == ".csv" else self._xlsx_rows(report)
            for location, values, formulas in source:
                self._handle_row(location, values, formulas, rows, report)
            if suffix == ".xlsx":
                self._load_xlsx_extras(rows, agent_locs, extra_edges, report)
            else:
                self._load_csv_extras(rows, agent_locs, extra_edges)
        except _SourceProblem:
            return {}, {}, [], report
        except Exception as e:  # unreadable, locked, corrupt ...
            report.add("SOURCE_READ_ERROR", where, f"Could not read the file: {e}", error=e)
            return {}, {}, [], report

        self._check_dependencies(rows, report)
        return rows, agent_locs, extra_edges, report

    def _parse_agent_record(
        self,
        headers: list[str],
        raw: list[str],
        location: str,
        dest_key: str,
        rows: dict[str, _Row],
        agent_locs: dict[str, str],
    ) -> None:
        if not any(c.strip() for c in raw):
            return
        vals = _row_dict(headers, raw)
        task_id = self._text(vals.get("ID"))
        title = self._text(vals.get("Title"))
        if not task_id or not title:
            return
        raw_status = self._text(vals.get("Status")) or "open"
        status = self._status.get(raw_status.lower())
        if status is None:
            try:
                status = TaskStatus(raw_status.lower())
            except ValueError:
                status = TaskStatus.OPEN
        owners = [o for o in _OWNER_SPLIT.split(self._text(vals.get("Owner"))) if o]
        due = self._date(vals.get("Due")) if not self._empty(vals.get("Due")) else None
        est = (
            self._estimate(vals.get("Estimate")) if not self._empty(vals.get("Estimate")) else None
        )
        milestone = self._text(vals.get("Milestone")) or None
        labels = [lbl.strip() for lbl in self._text(vals.get("Labels")).split(",") if lbl.strip()]
        deps: list[TaskRef] = []
        seams: list[str] = []
        for token in _DEP_SPLIT.split(self._text(vals.get("Depends On"))):
            token = token.strip()
            if not token:
                continue
            if _SEAM.match(token) and not token.startswith(f"{self.instance}#"):
                seams.append(token)
            elif (ref := self._dep_ref(token)) is not None:
                deps.append(ref)
        desc = vals.get("Description", "").strip()
        rows[task_id] = _Row(
            task=Task(
                ref=TaskRef(tracker=self.name, project=self.instance, id=task_id),
                title=title,
                status=status,
                assignees=owners,
                due=due,
                estimate_hours=est,
                labels=labels,
                milestone=milestone,
                description=desc or None,
                waits_for=seams,
            ),
            depends_on=deps,
            location=location,
        )
        agent_locs[task_id] = dest_key

    def _apply_notes_table(
        self, headers: list[str], data: list[list[str]], rows: dict[str, _Row]
    ) -> None:
        for raw in data:
            vals = _row_dict(headers, raw)
            task_id = self._text(vals.get("Task"))
            if not task_id or task_id not in rows:
                continue
            when_raw = self._text(vals.get("When (UTC)"))
            try:
                when = datetime.fromisoformat(when_raw) if when_raw else datetime.now(UTC)
            except ValueError:
                when = datetime.now(UTC)
            who = self._text(vals.get("Who")) or "agent"
            note = vals.get("Note", "").strip()
            audit = vals.get("Audit", "").strip()
            body = f"{note}\n\n{audit}".strip() if audit else note
            rows[task_id].task.comments.append(Comment(author=who, body=body, created_at=when))

    def _apply_deps_table(
        self, headers: list[str], data: list[list[str]], extra_edges: list[Edge]
    ) -> None:
        for raw in data:
            vals = _row_dict(headers, raw)
            b1, b2 = self._text(vals.get("Blocker")), self._text(vals.get("Blocked"))
            if not b1 or not b2:
                continue
            src = self._dep_ref(b1)
            dst = self._dep_ref(b2)
            if src is not None and dst is not None:
                extra_edges.append(Edge(source=src, target=dst))

    def _load_xlsx_extras(
        self,
        rows: dict[str, _Row],
        agent_locs: dict[str, str],
        extra_edges: list[Edge],
        report: CoverageReport,
    ) -> None:
        import openpyxl

        agent_sheets = {sheet for sheet, _, _ in _RECORD_DEST.values()}
        paths = [self.path]
        if self.companion_path.exists():
            paths.append(self.companion_path)

        # Read appended tasks from companion workbook first if present.
        if self.companion_path.exists():
            wb_comp = openpyxl.load_workbook(self.companion_path, read_only=True, data_only=True)
            try:
                wb_main = openpyxl.load_workbook(self.path, read_only=True, data_only=True)
                try:
                    main_sheet = self.options.sheet or wb_main.sheetnames[0]
                finally:
                    wb_main.close()
                if main_sheet in wb_comp.sheetnames:
                    ws = wb_comp[main_sheet]
                    hr = self.options.header_row
                    it = ws.iter_rows(min_row=hr, values_only=True)
                    header = next(it, None) or ()
                    headers = ["" if c is None else str(c).strip() for c in header]
                    for idx, vals in enumerate(it, start=hr + 1):
                        row = {
                            h: (vals[i] if i < len(vals) else None)
                            for i, h in enumerate(headers)
                            if h
                        }
                        self._handle_row(
                            f"{self.companion_path.name}:{main_sheet}!row {idx}",
                            row,
                            {},
                            rows,
                            report,
                        )
            finally:
                wb_comp.close()

        for wb_path in paths:
            wb = openpyxl.load_workbook(wb_path, read_only=True, data_only=True)
            try:
                for sheet in sorted(agent_sheets):
                    if sheet in wb.sheetnames:
                        headers, data = _read_xlsx_table(wb[sheet])
                        for idx, raw in enumerate(data, start=2):
                            self._parse_agent_record(
                                headers,
                                raw,
                                f"{wb_path.name}:{sheet}!row {idx}",
                                sheet,
                                rows,
                                agent_locs,
                            )
                if _NOTES_DEST[0] in wb.sheetnames:
                    headers, data = _read_xlsx_table(wb[_NOTES_DEST[0]])
                    self._apply_notes_table(headers, data, rows)
                if _DEPS_DEST[0] in wb.sheetnames:
                    headers, data = _read_xlsx_table(wb[_DEPS_DEST[0]])
                    self._apply_deps_table(headers, data, extra_edges)
            finally:
                wb.close()

    def _load_csv_extras(
        self,
        rows: dict[str, _Row],
        agent_locs: dict[str, str],
        extra_edges: list[Edge],
    ) -> None:
        seen_csv: set[str] = set()
        for _, csv_name, _ in _RECORD_DEST.values():
            if csv_name in seen_csv:
                continue
            seen_csv.add(csv_name)
            p = self.path.parent / csv_name
            if p.exists():
                headers, data = _read_csv_table(p)
                for idx, raw in enumerate(data, start=2):
                    self._parse_agent_record(
                        headers, raw, f"{csv_name}:row {idx}", csv_name, rows, agent_locs
                    )
        notes_p = self.path.parent / _NOTES_DEST[1]
        if notes_p.exists():
            headers, data = _read_csv_table(notes_p)
            self._apply_notes_table(headers, data, rows)
        deps_p = self.path.parent / _DEPS_DEST[1]
        if deps_p.exists():
            headers, data = _read_csv_table(deps_p)
            self._apply_deps_table(headers, data, extra_edges)

    async def list_dependencies(self, ref: TaskRef) -> list[Edge]:
        rows, _, extra_edges, _ = self._load()
        if ref.id not in rows:
            raise TaskNotFoundError(str(ref))
        edges = await super().list_dependencies(ref)
        seen = {(str(e.source), str(e.target), e.kind) for e in edges}
        for e in extra_edges:
            if ref in (e.source, e.target):
                key = (str(e.source), str(e.target), e.kind)
                if key not in seen:
                    seen.add(key)
                    edges.append(e)
        return edges

    # --------------------------------------------------------------- writing

    def _require_writes(self) -> None:
        if not self.capabilities.writes:
            raise ReadOnlyAdapterError(
                "writes are disabled for this spreadsheet (set project.allow_writes: true)"
            )

    def _status_word(self, status: TaskStatus) -> str:
        custom = self.options.status_map.get(status)
        return custom[0] if custom else _WRITE_STATUS[status]

    def _next_id(
        self, rows: dict[str, _Row], agent_locs: dict[str, str], kind: RecordType | None
    ) -> str:
        if kind is not None:
            prefix = _RECORD_DEST[kind][2]
            nums = [
                int(tid.split("-", 1)[1])
                for tid in rows
                if tid.startswith(f"{prefix}-") and tid.split("-", 1)[1].isdigit()
            ]
            n = max(nums, default=0) + 1
            while f"{prefix}-{n}" in rows:
                n += 1
            return f"{prefix}-{n}"

        user_ids = [tid for tid in rows if tid not in agent_locs]
        prefix, width, best_n = "T-", 0, 0
        for tid in user_ids:
            if m := re.match(r"^([A-Za-z]+-)(\d+)$", tid):
                prefix = m.group(1)
                width = max(width, len(m.group(2)))
                best_n = max(best_n, int(m.group(2)))
        n = best_n + 1
        while True:
            cand = f"{prefix}{str(n).zfill(width)}" if width else f"{prefix}{n}"
            if cand not in rows:
                return cand
            n += 1

    def _ensure_backup(self) -> None:
        if self.path.exists() and not self.backup_path.exists():
            shutil.copy2(self.path, self.backup_path)

    def _xlsx_write_target(self) -> tuple[Any, Path, str]:
        """Return (workbook, save_path, main_sheet_name), falling back to companion if needed."""
        import openpyxl

        wb_orig = openpyxl.load_workbook(self.path)
        main_sheet = self.options.sheet or wb_orig.sheetnames[0]
        if self.companion_path.exists() or _has_unpreservable_xlsx(wb_orig):
            if _has_unpreservable_xlsx(wb_orig):
                self.last_write_notice = (
                    f"{self.path.name} contains charts, pivot tables, images, macros or "
                    "formulas that openpyxl cannot preserve; "
                    f"wrote to {self.companion_path.name} instead."
                )
            wb_orig.close()
            if self.companion_path.exists():
                return openpyxl.load_workbook(self.companion_path), self.companion_path, main_sheet
            wb_comp = openpyxl.Workbook()
            ws = wb_comp.active
            assert ws is not None
            ws.title = main_sheet
            # Copy task sheet headers into companion so appended work items stay valid.
            wb_ro = openpyxl.load_workbook(self.path, read_only=True, data_only=True)
            try:
                it = wb_ro[main_sheet].iter_rows(min_row=self.options.header_row, values_only=True)
                header = next(it, None) or ()
                for col_i, h in enumerate(header, start=1):
                    ws.cell(row=self.options.header_row, column=col_i, value=h)
            finally:
                wb_ro.close()
            return wb_comp, self.companion_path, main_sheet

        self.last_write_notice = None
        self._ensure_backup()
        return wb_orig, self.path, main_sheet

    @staticmethod
    def _ensure_xlsx_sheet(wb: Any, title: str, headers: list[str]) -> Any:
        if title in wb.sheetnames:
            return wb[title]
        ws = wb.create_sheet(title=title)
        ws.append(headers)
        return ws

    @staticmethod
    def _append_xlsx_row(ws: Any, values_by_col: dict[int, Any], start_row: int = 1) -> None:
        last_non_empty = start_row
        for r in range(start_row, ws.max_row + 1):
            if any(
                ws.cell(row=r, column=c).value not in (None, "")
                for c in range(1, ws.max_column + 1)
            ):
                last_non_empty = r
        row_idx = last_non_empty + 1
        for col_idx, val in values_by_col.items():
            _set_text(ws, row_idx, col_idx, val)

    def _append_csv_table(self, path: Path, headers: list[str], row: list[str]) -> None:
        if path.exists():
            existing_headers, data = _read_csv_table(path)
            if existing_headers:
                headers = existing_headers
        else:
            data = []
        data.append([_csv_safe(v) for v in row])
        _atomic_write_csv(path, headers, data)

    def _append_note(self, task_id: str, note: str, meta: AuditMeta) -> None:
        row = [
            task_id,
            datetime.now(UTC).isoformat(),
            meta.actor,
            note,
            render_audit_footer(meta, signing_key=self.signing_key),
        ]
        if self.path.suffix.lower() == ".csv":
            self._append_csv_table(self.path.parent / _NOTES_DEST[1], _NOTES_HEADERS, row)
        else:
            wb, target, _ = self._xlsx_write_target()
            try:
                ws = self._ensure_xlsx_sheet(wb, _NOTES_DEST[0], _NOTES_HEADERS)
                self._append_xlsx_row(ws, {i + 1: v for i, v in enumerate(row)})
                _atomic_save_xlsx(wb, target)
            finally:
                wb.close()

    def _record_row(self, task_id: str, new: NewTask, meta: AuditMeta) -> list[str]:
        assert new.type is not None
        return [
            task_id,
            new.type.value,
            new.title,
            self._status_word(TaskStatus.OPEN),
            ", ".join(new.assignees),
            new.due.isoformat() if new.due else "",
            format_hours(new.estimate_hours) if new.estimate_hours is not None else "",
            new.milestone or "",
            ", ".join(b.id for b in new.blocked_by),
            ", ".join(new.labels),
            new.description,
            render_audit_footer(meta, signing_key=self.signing_key),
        ]

    def _append_work_item(self, task_id: str, new: NewTask, meta: AuditMeta) -> None:
        cols = self.options.columns
        mapped_vals: dict[str, str] = {
            cols.id: task_id,
            cols.title: new.title,
            cols.status: self._status_word(TaskStatus.OPEN),
        }
        if cols.due and new.due is not None:
            mapped_vals[cols.due] = new.due.isoformat()
        if cols.owner and new.assignees:
            mapped_vals[cols.owner] = ", ".join(new.assignees)
        if cols.depends_on and new.blocked_by:
            mapped_vals[cols.depends_on] = ", ".join(b.id for b in new.blocked_by)
        if cols.estimate and new.estimate_hours is not None:
            mapped_vals[cols.estimate] = format_hours(new.estimate_hours)
        if cols.notes and new.description:
            mapped_vals[cols.notes] = new.description

        extra_deps = [b for b in new.blocked_by] if (new.blocked_by and not cols.depends_on) else []

        if self.path.suffix.lower() == ".csv":
            self._ensure_backup()
            headers, data = _read_csv_table(self.path)
            row = [_csv_safe(mapped_vals.get(h, "")) for h in headers]
            data.append(row)
            _atomic_write_csv(self.path, headers, data)
        else:
            wb, target, main_sheet = self._xlsx_write_target()
            try:
                ws = wb[main_sheet]
                hr = self.options.header_row
                col_pos = {
                    str(ws.cell(row=hr, column=c).value).strip(): c
                    for c in range(1, ws.max_column + 1)
                    if ws.cell(row=hr, column=c).value not in (None, "")
                }
                if cols.depends_on and cols.depends_on not in col_pos and new.blocked_by:
                    extra_deps = list(new.blocked_by)
                values_by_col = {col_pos[h]: v for h, v in mapped_vals.items() if h in col_pos}
                self._append_xlsx_row(ws, values_by_col, start_row=hr)
                _atomic_save_xlsx(wb, target)
            finally:
                wb.close()

        for b in extra_deps:
            self._append_dep_row(b.id, task_id, meta)
        self._append_note(task_id, f"Created by agent-pm: {new.title}\n\n_{meta.reason}_", meta)

    def _append_dep_row(self, blocker_id: str, blocked_id: str, meta: AuditMeta) -> None:
        row = [blocker_id, blocked_id, render_audit_footer(meta, signing_key=self.signing_key)]
        if self.path.suffix.lower() == ".csv":
            self._append_csv_table(self.path.parent / _DEPS_DEST[1], _DEP_HEADERS, row)
        else:
            wb, target, _ = self._xlsx_write_target()
            try:
                ws = self._ensure_xlsx_sheet(wb, _DEPS_DEST[0], _DEP_HEADERS)
                self._append_xlsx_row(ws, {i + 1: v for i, v in enumerate(row)})
                _atomic_save_xlsx(wb, target)
            finally:
                wb.close()

    async def create_task(self, project: str, new: NewTask, meta: AuditMeta) -> Task:
        self._require_writes()
        if project != self.instance:
            raise TaskNotFoundError(f"{project}: unknown sheet instance")
        rows, agent_locs, _, report = self._load()
        if report.has_errors:
            raise ReadOnlyAdapterError(report.warnings[0].message)
        for other in [*new.blocked_by, *([new.parent] if new.parent else [])]:
            if (other.tracker, other.project) != (self.name, self.instance) or other.id not in rows:
                raise TaskNotFoundError(str(other))
        if self.path.suffix.lower() == ".xlsx" and len(new.description) > _MAX_XLSX_CELL:
            raise ValueError(f"description exceeds Excel's {_MAX_XLSX_CELL}-character cell limit")
        task_id = self._next_id(rows, agent_locs, new.type)
        if new.type is not None:
            sheet_name, csv_name, _ = _RECORD_DEST[new.type]
            row = self._record_row(task_id, new, meta)
            if self.path.suffix.lower() == ".csv":
                self._append_csv_table(self.path.parent / csv_name, _RECORD_HEADERS, row)
            else:
                wb, target, _ = self._xlsx_write_target()
                try:
                    ws = self._ensure_xlsx_sheet(wb, sheet_name, _RECORD_HEADERS)
                    self._append_xlsx_row(ws, {i + 1: v for i, v in enumerate(row)})
                    _atomic_save_xlsx(wb, target)
                finally:
                    wb.close()
        else:
            self._append_work_item(task_id, new, meta)
        self._cache = None
        return await self.get_task(TaskRef(tracker=self.name, project=self.instance, id=task_id))

    async def add_dependency(self, blocker: TaskRef, blocked: TaskRef, meta: AuditMeta) -> None:
        self._require_writes()
        rows, _, extra_edges, _ = self._load()
        for ref in (blocker, blocked):
            if (ref.tracker, ref.project) != (self.name, self.instance) or ref.id not in rows:
                raise TaskNotFoundError(str(ref))
        already = (
            any(e.source == blocker and e.target == blocked for e in extra_edges)
            or blocker in rows[blocked.id].depends_on
        )
        if not already:
            self._append_dep_row(blocker.id, blocked.id, meta)
            self._append_note(
                blocked.id,
                f"Linked by agent-pm: blocked by {blocker.id}.\n\n_{meta.reason}_",
                meta,
            )
            self._cache = None

    async def add_comment(self, ref: TaskRef, markdown: str, meta: AuditMeta) -> None:
        self._require_writes()
        await self.get_task(ref)
        self._append_note(ref.id, markdown, meta)
        self._cache = None

    async def update_fields(self, ref: TaskRef, patch: TaskPatch, meta: AuditMeta) -> Task:
        self._require_writes()
        rows, agent_locs, _, _ = self._load()
        if (ref.tracker, ref.project) != (self.name, self.instance) or ref.id not in rows:
            raise TaskNotFoundError(str(ref))
        if ref.id not in agent_locs:
            raise ReadOnlyAdapterError(
                f"existing rows in {self.path.name} are read-only; "
                "only agent-owned sheets can be updated"
            )
        before = rows[ref.id].task
        updates: dict[str, str] = {}
        changes: list[str] = []
        if patch.status is not None and patch.status != before.status:
            updates["Status"] = self._status_word(patch.status)
            changes.append(f"status {before.status.value} → {patch.status.value}")
        if patch.due is not None and patch.due != before.due:
            updates["Due"] = patch.due.isoformat()
            changes.append(f"due {before.due or '-'} → {patch.due}")
        if patch.estimate_hours is not None and patch.estimate_hours != before.estimate_hours:
            updates["Estimate"] = format_hours(patch.estimate_hours)
            changes.append(f"estimate → {format_hours(patch.estimate_hours)}")
        if patch.assignees is not None and sorted(patch.assignees) != sorted(before.assignees):
            updates["Owner"] = ", ".join(patch.assignees)
            changes.append(
                f"assignees {', '.join(before.assignees) or '-'} → {', '.join(patch.assignees)}"
            )
        if patch.add_labels or patch.remove_labels:
            labels = [lbl for lbl in before.labels if lbl not in patch.remove_labels]
            labels += [lbl for lbl in patch.add_labels if lbl not in labels]
            updates["Labels"] = ", ".join(labels)
            if patch.add_labels:
                changes.append("labels +" + ", +".join(patch.add_labels))
            if patch.remove_labels:
                changes.append("labels -" + ", -".join(patch.remove_labels))

        dest_key = agent_locs[ref.id]
        if updates:
            if self.path.suffix.lower() == ".csv":
                p = self.path.parent / dest_key
                headers, data = _read_csv_table(p)
                col_idx = {h: i for i, h in enumerate(headers)}
                id_i = col_idx["ID"]
                for row in data:
                    if id_i < len(row) and row[id_i].strip() == ref.id:
                        while len(row) < len(headers):
                            row.append("")
                        for col_name, val in updates.items():
                            if col_name in col_idx:
                                row[col_idx[col_name]] = _csv_safe(val)
                        break
                _atomic_write_csv(p, headers, data)
            else:
                wb, target, _ = self._xlsx_write_target()
                try:
                    ws = wb[dest_key]
                    col_idx = {
                        str(ws.cell(row=1, column=c).value).strip(): c
                        for c in range(1, ws.max_column + 1)
                        if ws.cell(row=1, column=c).value not in (None, "")
                    }
                    id_col = col_idx["ID"]
                    for r in range(2, ws.max_row + 1):
                        if str(ws.cell(row=r, column=id_col).value or "").strip() == ref.id:
                            for col_name, val in updates.items():
                                if col_name in col_idx:
                                    _set_text(ws, r, col_idx[col_name], val)
                            break
                    _atomic_save_xlsx(wb, target)
                finally:
                    wb.close()
            self._append_note(
                ref.id,
                "Updated by agent-pm: " + "; ".join(changes) + f".\n\n_{meta.reason}_",
                meta,
            )
            self._cache = None
        return await self.get_task(ref)

    def _csv_rows(
        self, report: CoverageReport
    ) -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:
        with self.path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            hr = self.options.header_row
            for _ in range(hr - 1):
                next(reader, None)
            headers = [h.strip() for h in next(reader, [])]
            self._check_headers(headers, f"{self.path.name}:row {hr}", report)
            for idx, raw in enumerate(reader, start=hr + 1):
                values = {}
                for i, h in enumerate(headers):
                    if h and h not in values:
                        values[h] = raw[i] if i < len(raw) else None
                yield f"{self.path.name}:row {idx}", values, {}

    def _xlsx_rows(
        self, report: CoverageReport
    ) -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:
        import openpyxl

        wb_values = openpyxl.load_workbook(self.path, read_only=True, data_only=True)
        wb_formulas = openpyxl.load_workbook(self.path, read_only=True, data_only=False)
        try:
            name = self.options.sheet or wb_values.sheetnames[0]
            if name not in wb_values.sheetnames:
                report.add(
                    "SHEET_NOT_FOUND",
                    self.path.name,
                    f"Sheet '{name}' not found. Sheets: {', '.join(wb_values.sheetnames)}",
                    sheet=name,
                    sheets=", ".join(wb_values.sheetnames),
                )
                raise _SourceProblem
            hr = self.options.header_row
            values_iter = wb_values[name].iter_rows(min_row=hr, values_only=True)
            formula_iter = wb_formulas[name].iter_rows(min_row=hr, values_only=True)
            header = next(values_iter, None) or ()
            next(formula_iter, None)
            headers = ["" if c is None else str(c).strip() for c in header]
            self._check_headers(headers, f"{name}!row {hr}", report)
            for idx, (vals, forms) in enumerate(
                zip(values_iter, formula_iter, strict=False), start=hr + 1
            ):
                row: dict[str, Any] = {}
                raw: dict[str, Any] = {}
                for i, h in enumerate(headers):
                    if h and h not in row:
                        row[h] = vals[i] if i < len(vals) else None
                        raw[h] = forms[i] if i < len(forms) else None
                yield f"{name}!row {idx}", row, raw
        finally:
            wb_values.close()
            wb_formulas.close()


class _SourceProblem(Exception):
    """Internal: the source is unusable; details are already in the report."""

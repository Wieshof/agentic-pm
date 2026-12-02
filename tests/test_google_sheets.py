"""Google Sheets adapter against a small in-memory fake of the Sheets API v4."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from agentic_pm.adapters import AuditMeta, Channel, TaskPatch, TaskRef, TaskStatus
from agentic_pm.adapters.base import ReadOnlyAdapterError, TaskNotFoundError, TrackerAdapter
from agentic_pm.adapters.google_sheets import (
    SCOPE_READ,
    SCOPE_WRITE,
    GoogleSheetsAdapter,
    GoogleSheetsError,
    GoogleSheetsOptions,
    column_letter,
    load_service_account,
)
from agentic_pm.adapters.multi import source_env
from agentic_pm.adapters.registry import AdapterConfigError, build_adapter
from agentic_pm.audit import audit_meta_in
from agentic_pm.config.team import Project, TeamConfig
from agentic_pm.testing import AdapterContract

SHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()
ACCOUNT = {
    "type": "service_account",
    "client_email": "agent-pm@demo-project.iam.gserviceaccount.com",
    "private_key": PEM,
    "private_key_id": "k1",
    "token_uri": "https://oauth2.googleapis.com/token",
}
SIGNING_KEY = "s" * 40
META = AuditMeta(actor="sam", channel=Channel.SIGNAL, reason="Sam confirmed in chat")
# 2026-11-20 as a Sheets serial number (days since 1899-12-30)
NOV_20 = (date(2026, 11, 20) - date(1899, 12, 30)).days


def _a1_row_col(cell: str) -> tuple[int, int]:
    m = re.fullmatch(r"([A-Z]+)(\d+)", cell)
    assert m, cell
    col = 0
    for ch in m.group(1):
        col = col * 26 + ord(ch) - 64
    return int(m.group(2)) - 1, col - 1


def _split_range(rng: str) -> tuple[str, str | None]:
    tab, _, cells = rng.partition("!")
    if tab.startswith("'"):
        tab = tab[1:-1].replace("''", "'")
    return tab, cells or None


class FakeSheets:
    """Tabs as lists of rows; enough of the API for the adapter, plus a request log."""

    def __init__(self, tabs: dict[str, list[list[Any]]]) -> None:
        self.tabs = tabs
        self.calls: list[tuple[str, str]] = []
        self.tokens_issued = 0
        self.scopes: list[str] = []
        self.denied = False
        self.reject_token_once = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.startswith(ACCOUNT["token_uri"]):
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            claims = jwt.decode(
                unquote(form["assertion"]),
                KEY.public_key(),
                algorithms=["RS256"],
                audience=ACCOUNT["token_uri"],
            )
            assert claims["iss"] == ACCOUNT["client_email"]
            self.scopes.append(claims["scope"])
            self.tokens_issued += 1
            return httpx.Response(
                200, json={"access_token": f"tok{self.tokens_issued}", "expires_in": 3600}
            )
        assert req.headers["Authorization"].startswith("Bearer tok")
        if self.reject_token_once:
            self.reject_token_once = False
            return httpx.Response(401, json={})
        if self.denied:
            return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED"}})
        path = unquote(req.url.path)
        prefix = f"/v4/spreadsheets/{SHEET_ID}"
        if not path.startswith(prefix):
            return httpx.Response(404, json={})
        rest = path[len(prefix) :]
        self.calls.append((req.method, rest))
        body = json.loads(req.content) if req.content else {}
        if req.method == "GET" and rest == "":
            return httpx.Response(
                200, json={"sheets": [{"properties": {"title": t}} for t in self.tabs]}
            )
        if req.method == "GET" and rest == "/values:batchGet":
            assert req.url.params["valueRenderOption"] == "UNFORMATTED_VALUE"
            out = []
            for rng in req.url.params.get_list("ranges"):
                tab, _ = _split_range(rng)
                out.append({"range": rng, "values": [list(r) for r in self.tabs[tab]]})
            return httpx.Response(200, json={"valueRanges": out})
        if req.method == "POST" and rest == "/values:batchUpdate":
            assert body["valueInputOption"] == "USER_ENTERED"
            for item in body["data"]:
                tab, cells = _split_range(item["range"])
                assert cells
                r, c = _a1_row_col(cells)
                grid = self.tabs[tab]
                while len(grid) <= r:
                    grid.append([])
                while len(grid[r]) <= c:
                    grid[r].append("")
                value = item["values"][0][0]
                if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    value = (date.fromisoformat(value) - date(1899, 12, 30)).days  # a date cell
                elif isinstance(value, str) and value.startswith("'"):
                    value = value[1:]
                grid[r][c] = value
            return httpx.Response(200, json={})
        if req.method == "POST" and rest == ":batchUpdate":
            title = body["requests"][0]["addSheet"]["properties"]["title"]
            if title in self.tabs:
                return httpx.Response(400, json={})
            self.tabs[title] = []
            return httpx.Response(200, json={})
        if req.method == "PUT" and rest.startswith("/values/"):
            tab, _ = _split_range(rest[len("/values/") :])
            self.tabs[tab][:1] = body["values"]
            return httpx.Response(200, json={})
        if req.method == "POST" and rest.endswith(":append"):
            tab, _ = _split_range(rest[len("/values/") : -len(":append")])
            assert req.url.params["valueInputOption"] == "RAW"
            self.tabs[tab].extend(body["values"])
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})


def tasks_tab() -> list[list[Any]]:
    return [
        ["ID", "Task", "Status", "Due", "Owner", "Depends On", "Estimate"],
        ["T-1", "Design flyer", "erledigt", NOV_20 - 10, "Kim", "", 4],
        ["T-2", "Print files", "in Arbeit", NOV_20, "Sam", "T-1", "2d"],
        ["T-3", "Client launch", "offen", "TBD", "", "T-2, T-9", ""],
        ["", "Row without an id", "offen", "", "", "", ""],
        ["T-4", "Bake cake", "maybe later", "", "", "", ""],
    ]


def adapter(
    fake: FakeSheets, *, writes: bool = True, cache: int = 30, **options: Any
) -> GoogleSheetsAdapter:
    options.setdefault("columns", {"estimate": "Estimate"})
    return GoogleSheetsAdapter(
        "team",
        GoogleSheetsOptions(spreadsheet_id=SHEET_ID, cache_seconds=cache, **options),
        ACCOUNT,
        allow_writes=writes,
        signing_key=SIGNING_KEY,
        transport=fake.transport(),
    )


def ref(task_id: str) -> TaskRef:
    return TaskRef(tracker="google-sheets", project="team", id=task_id)


# ------------------------------------------------------------------- reading


async def test_reads_tasks_with_the_spreadsheet_rules() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    a = adapter(fake)
    tasks = {t.ref.id: t for t in await a.list_tasks("team", include_closed=True)}
    assert set(tasks) == {"T-1", "T-2", "T-3"}
    t2 = tasks["T-2"]
    assert t2.status is TaskStatus.IN_PROGRESS
    assert t2.due == date(2026, 11, 20)  # date cell (serial number)
    assert t2.assignees == ["Sam"] and t2.estimate_hours == 16
    assert tasks["T-1"].estimate_hours == 4
    assert [t.ref.id for t in await a.list_tasks("team")] == ["T-2", "T-3"]

    cov = a.last_coverage
    assert cov is not None and cov.tasks_loaded == 3
    codes = {w.code: w for w in cov.warnings}
    assert set(codes) == {
        "INVALID_DUE_DATE",
        "MISSING_TASK_ID",
        "UNKNOWN_STATUS",
        "DANGLING_DEPENDENCY",
    }
    assert codes["MISSING_TASK_ID"].location == "Tasks!row 5"
    assert codes["DANGLING_DEPENDENCY"].params["dep"] == "T-9"

    edges = await a.list_dependencies(ref("T-2"))
    assert {(e.source.id, e.target.id) for e in edges} == {("T-1", "T-2"), ("T-2", "T-3")}


async def test_one_read_is_reused_within_cache_seconds() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    a = adapter(fake)
    await a.list_tasks("team")
    await a.get_task(ref("T-2"))
    await a.list_dependencies(ref("T-2"))
    assert [c for c in fake.calls if c[1] == "/values:batchGet"] == [("GET", "/values:batchGet")]
    assert fake.tokens_issued == 1


async def test_picks_the_named_tab_and_reports_a_missing_one() -> None:
    fake = FakeSheets({"Intro": [["Welcome"]], "Tasks": tasks_tab()})
    assert await adapter(fake, sheet="Tasks").list_tasks("team")
    a = adapter(fake, sheet="Todo")
    assert await a.list_tasks("team") == []
    assert a.last_coverage is not None and a.last_coverage.has_errors
    assert a.last_coverage.warnings[0].code == "SHEET_NOT_FOUND"


async def test_no_access_says_whom_to_share_with() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    fake.denied = True
    a = adapter(fake)
    assert await a.list_tasks("team") == []
    w = a.last_coverage.warnings[0] if a.last_coverage else None
    assert w is not None and w.code == "SOURCE_ACCESS_DENIED" and w.severity == "error"
    assert w.params["account"] == ACCOUNT["client_email"]
    from agentic_pm.briefs.coverage_text import render_warning

    assert ACCOUNT["client_email"] in render_warning(w, "de")


async def test_expired_token_is_renewed_once() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    fake.reject_token_once = True
    assert await adapter(fake).list_tasks("team")
    assert fake.tokens_issued == 2


async def test_read_only_scope_without_allow_writes() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    a = adapter(fake, writes=False)
    await a.list_tasks("team")
    assert fake.scopes == [SCOPE_READ]
    with pytest.raises(ReadOnlyAdapterError):
        await a.add_comment(ref("T-2"), "hi", META)
    with pytest.raises(ReadOnlyAdapterError):
        await a.update_fields(ref("T-2"), TaskPatch(status=TaskStatus.DONE), META)
    await adapter(fake, writes=True).list_tasks("team")
    assert fake.scopes[-1] == SCOPE_WRITE


# ------------------------------------------------------------------- writing


async def test_notes_go_to_their_own_tab_and_come_back_as_comments() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    before = [list(r) for r in fake.tabs["Tasks"]]
    a = adapter(fake)
    await a.add_comment(ref("T-2"), "Printer needs the files as PDF/X.", META)
    await a.add_comment(ref("T-2"), '=HYPERLINK("http://evil")', META)
    assert fake.tabs["Tasks"] == before  # the task tab is untouched
    notes = fake.tabs["agent-pm notes"]
    assert notes[0] == ["Task", "When (UTC)", "Who", "Note", "Audit"]
    assert [r[0] for r in notes[1:]] == ["T-2", "T-2"]
    assert notes[2][3] == '=HYPERLINK("http://evil")'  # stored as text (RAW), never a formula

    task = await a.get_task(ref("T-2"))
    assert [c.body.split("\n")[0] for c in task.comments] == [
        "Printer needs the files as PDF/X.",
        '=HYPERLINK("http://evil")',
    ]
    meta = audit_meta_in(task.comments[0].body, SIGNING_KEY)
    assert meta is not None and meta.actor == "sam"
    assert task.comments[0].author == ACCOUNT["client_email"]
    assert task.comments[0].created_at.tzinfo is not None


async def test_human_rows_in_the_notes_tab_are_read_too() -> None:
    notes = [
        ["Task", "When (UTC)", "Who", "Note", "Audit"],
        ["T-2", 46345.5, "Kim", "Called the printer", ""],
        ["T-2", "not a date", "Kim", "skipped", ""],
    ]
    fake = FakeSheets({"Tasks": tasks_tab(), "agent-pm notes": notes})
    task = await adapter(fake).get_task(ref("T-2"))
    assert [(c.author, c.body) for c in task.comments] == [("Kim", "Called the printer")]
    assert task.comments[0].created_at == datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    assert audit_meta_in(task.comments[0].body, SIGNING_KEY) is None  # not the agent's


async def test_update_writes_only_the_changed_cells_in_the_rows_current_place() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    a = adapter(fake)
    await a.list_tasks("team")
    # Someone sorts the sheet after the agent's last read: T-2 moves to row 2.
    rows = fake.tabs["Tasks"]
    rows[1], rows[2] = rows[2], rows[1]

    task = await a.update_fields(
        ref("T-2"),
        TaskPatch(status=TaskStatus.DONE, due=date(2026, 11, 27), assignees=["Sam", "Kim"]),
        META,
    )
    assert fake.tabs["Tasks"][1] == [
        "T-2",
        "Print files",
        "erledigt",
        NOV_20 + 7,
        "Sam, Kim",
        "T-1",
        "2d",
    ]
    assert fake.tabs["Tasks"][2][0] == "T-1"  # the other row is untouched
    assert task.status is TaskStatus.DONE and task.due == date(2026, 11, 27)
    assert task.assignees == ["Sam", "Kim"]
    note = task.comments[-1].body
    assert "status in_progress → done" in note and "Sam confirmed in chat" in note


async def test_status_uses_the_sheets_own_spelling_or_a_readable_default() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    a = adapter(fake)
    await a.update_fields(ref("T-3"), TaskPatch(status=TaskStatus.BLOCKED), META)
    assert fake.tabs["Tasks"][3][2] == "blocked"  # no blocked row yet: fallback word
    assert (await a.get_task(ref("T-3"))).status is TaskStatus.BLOCKED
    await a.update_fields(ref("T-3"), TaskPatch(status=TaskStatus.DONE), META)
    assert fake.tabs["Tasks"][3][2] == "erledigt"  # like T-1


async def test_estimate_is_written_in_the_sheets_unit() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    a = adapter(fake, estimate_unit="days")
    await a.update_fields(ref("T-3"), TaskPatch(estimate_hours=12), META)
    assert fake.tabs["Tasks"][3][6] == 1.5


async def test_unmapped_column_is_an_error_not_a_silent_drop() -> None:
    tab = [r[:3] for r in tasks_tab()]  # ID, Task, Status only
    fake = FakeSheets({"Tasks": tab})
    a = adapter(fake, columns={})
    with pytest.raises(GoogleSheetsError, match="no 'Due' column"):
        await a.update_fields(ref("T-2"), TaskPatch(due=date(2026, 12, 1)), META)
    assert "agent-pm notes" not in fake.tabs


async def test_formula_like_owner_text_stays_text() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    a = adapter(fake)
    await a.update_fields(ref("T-3"), TaskPatch(assignees=["=IMPORTXML(1)"]), META)
    batch = [c for c in fake.calls if c[1] == "/values:batchUpdate"]
    assert batch and fake.tabs["Tasks"][3][4] == "=IMPORTXML(1)"  # the fake strips the guard '


async def test_unknown_and_foreign_tasks_are_not_found() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    a = adapter(fake)
    with pytest.raises(TaskNotFoundError):
        await a.add_comment(ref("T-99"), "hi", META)
    with pytest.raises(TaskNotFoundError):
        await a.update_fields(
            TaskRef(tracker="google-sheets", project="other", id="T-2"),
            TaskPatch(status=TaskStatus.DONE),
            META,
        )
    with pytest.raises(TaskNotFoundError):
        await a.get_task(ref("T-4"))  # skipped row (unknown status)


async def test_no_write_while_the_sheet_is_unreadable() -> None:
    fake = FakeSheets({"Tasks": tasks_tab()})
    fake.denied = True
    with pytest.raises(GoogleSheetsError):
        await adapter(fake).update_fields(ref("T-2"), TaskPatch(status=TaskStatus.DONE), META)


# ------------------------------------------------------------- configuration


def test_options_accept_the_url_and_reject_junk() -> None:
    url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit#gid=0"
    assert GoogleSheetsOptions(spreadsheet_id=url).spreadsheet_id == SHEET_ID
    with pytest.raises(ValueError, match="sheet's id"):
        GoogleSheetsOptions(spreadsheet_id="../../drive/files")
    with pytest.raises(ValueError, match="different tab"):
        GoogleSheetsOptions(spreadsheet_id=SHEET_ID, sheet="Log", notes_sheet="Log")


def test_column_letters() -> None:
    assert [column_letter(i) for i in (0, 25, 26, 701, 702)] == ["A", "Z", "AA", "ZZ", "AAA"]


def test_service_account_from_file_or_json(tmp_path: Path) -> None:
    f = tmp_path / "key.json"
    f.write_text(json.dumps(ACCOUNT))
    assert load_service_account(str(f))["client_email"] == ACCOUNT["client_email"]
    assert load_service_account(json.dumps(ACCOUNT))["private_key_id"] == "k1"
    with pytest.raises(GoogleSheetsError, match="service-account key"):
        load_service_account(json.dumps({"type": "authorized_user"}))
    with pytest.raises(GoogleSheetsError, match="https"):
        load_service_account(json.dumps({**ACCOUNT, "token_uri": "http://evil.test/token"}))
    with pytest.raises(GoogleSheetsError, match="can't read"):
        load_service_account(str(tmp_path / "missing.json"))


def test_registry_builds_it_and_explains_a_missing_key() -> None:
    project = Project(
        tracker="google-sheets",
        repo="team",
        leads=["a"],
        allow_writes=True,
        tracker_options={"spreadsheet_id": SHEET_ID},
    )
    with pytest.raises(AdapterConfigError, match="AGENT_PM_GOOGLE_SERVICE_ACCOUNT"):
        build_adapter(project, env={})
    a = build_adapter(project, env={"AGENT_PM_GOOGLE_SERVICE_ACCOUNT": json.dumps(ACCOUNT)})
    assert isinstance(a, GoogleSheetsAdapter) and a.capabilities.writes


def test_team_yaml_validation() -> None:
    base = {
        "project": {"tracker": "google-sheets", "repo": "team", "leads": ["a"]},
        "people": {"a": {}},
    }
    base["project"]["tracker_options"] = {"spreadsheet_id": SHEET_ID}
    TeamConfig.model_validate(base)
    base["project"]["tracker_options"] = {"spreadsheet_id": "nope"}
    with pytest.raises(ValueError, match=r"tracker_options\.spreadsheet_id"):
        TeamConfig.model_validate(base)
    base["project"]["tracker_options"] = {}
    with pytest.raises(ValueError, match="spreadsheet_id"):
        TeamConfig.model_validate(base)


def test_each_source_can_have_its_own_service_account() -> None:
    cfg = TeamConfig.model_validate(
        {
            "project": {"leads": ["a"]},
            "people": {"a": {}},
            "sources": {
                "client": {
                    "tracker": "google-sheets",
                    "project": "client",
                    "tracker_options": {"spreadsheet_id": SHEET_ID},
                }
            },
        }
    )
    env = source_env(cfg, "client", {"AGENT_PM_CLIENT_GOOGLE_SERVICE_ACCOUNT": "/keys/c.json"})
    assert env["AGENT_PM_GOOGLE_SERVICE_ACCOUNT"] == "/keys/c.json"


class TestGoogleSheetsContract(AdapterContract):
    project = "team"
    existing_id = "T-2"
    missing_id = "T-999"

    async def make(self) -> TrackerAdapter:
        return adapter(FakeSheets({"Tasks": tasks_tab()}), writes=False)

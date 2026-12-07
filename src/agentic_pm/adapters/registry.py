"""Adapter registry: built-in adapters plus plugins via entry points.

A third-party package can add a tracker without touching this repository:

    # pyproject.toml of the plugin
    [project.entry-points."agentic_pm.adapters"]
    youtrack = "agentic_pm_youtrack:build"

where `build(project, env) -> TrackerAdapter`. Secrets come from `env` only.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from importlib.metadata import entry_points
from typing import TYPE_CHECKING

from agentic_pm.adapters.base import TrackerAdapter
from agentic_pm.adapters.catalog import load_catalog

if TYPE_CHECKING:
    from agentic_pm.config.team import Project

AdapterFactory = Callable[["Project", Mapping[str, str]], TrackerAdapter]
ENTRY_POINT_GROUP = "agentic_pm.adapters"
REPO_URL = "https://github.com/Wieshof/agentic-pm"


class AdapterConfigError(ValueError):
    pass


def _github(project: Project, env: Mapping[str, str]) -> TrackerAdapter:
    from agentic_pm.adapters.github import GitHubAdapter
    from agentic_pm.ingress import WebhookGate

    signing_key = env.get("AGENT_PM_SIGNING_KEY")
    return GitHubAdapter(
        token=env.get("AGENT_PM_GITHUB_TOKEN") or env.get("GITHUB_TOKEN"),
        api_url=project.base_url or "https://api.github.com",
        gate=WebhookGate(agent_accounts=project.agent_accounts, signing_key=signing_key),
        allow_writes=project.allow_writes,
        signing_key=signing_key,
        project=project.repo,
    )


def _openproject(project: Project, env: Mapping[str, str]) -> TrackerAdapter:
    from agentic_pm.adapters.openproject import OpenProjectAdapter

    if not project.base_url:
        raise AdapterConfigError("project.base_url is required for OpenProject")
    return OpenProjectAdapter(project.base_url, api_key=env.get("OPENPROJECT_API_KEY"))


def _gitea(project: Project, env: Mapping[str, str]) -> TrackerAdapter:
    from agentic_pm.adapters.gitea import GiteaAdapter
    from agentic_pm.ingress import WebhookGate

    if not project.base_url:
        raise AdapterConfigError("project.base_url is required for Gitea / Forgejo")
    return GiteaAdapter(
        project.base_url,
        token=env.get("AGENT_PM_GITEA_TOKEN"),
        project=project.repo,
        gate=WebhookGate(
            agent_accounts=project.agent_accounts,
            signing_key=env.get("AGENT_PM_SIGNING_KEY"),
        ),
    )


def _spreadsheet(project: Project, env: Mapping[str, str]) -> TrackerAdapter:
    from pydantic import ValidationError

    from agentic_pm.adapters.spreadsheet import SpreadsheetAdapter, SpreadsheetOptions

    try:
        options = SpreadsheetOptions.model_validate(project.tracker_options)
    except ValidationError as e:
        raise AdapterConfigError(f"project.tracker_options for spreadsheet: {e}") from e
    if not project.repo:
        raise AdapterConfigError("project.repo (the file path) is required for spreadsheets")
    return SpreadsheetAdapter(
        project.repo,
        options,
        allow_writes=project.allow_writes,
        signing_key=env.get("AGENT_PM_SIGNING_KEY"),
    )


def _google_sheets(project: Project, env: Mapping[str, str]) -> TrackerAdapter:
    from pydantic import ValidationError

    from agentic_pm.adapters.google_sheets import (
        ENV_KEY,
        GoogleSheetsAdapter,
        GoogleSheetsError,
        GoogleSheetsOptions,
        load_service_account,
    )

    try:
        options = GoogleSheetsOptions.model_validate(project.tracker_options)
    except ValidationError as e:
        raise AdapterConfigError(f"project.tracker_options for google-sheets: {e}") from e
    if not project.repo:
        raise AdapterConfigError("project.repo (a short name for this sheet) is required")
    if not env.get(ENV_KEY):
        raise AdapterConfigError(
            f"Google Sheets needs {ENV_KEY}: the path to a service-account key file "
            "(or the key's JSON). See docs/google-sheets.md"
        )
    try:
        account = load_service_account(env[ENV_KEY])
    except GoogleSheetsError as e:
        raise AdapterConfigError(str(e)) from e
    return GoogleSheetsAdapter(
        project.repo,
        options,
        account,
        allow_writes=project.allow_writes,
        signing_key=env.get("AGENT_PM_SIGNING_KEY"),
    )


_BUILTIN: dict[str, AdapterFactory] = {
    "github": _github,
    "openproject": _openproject,
    "gitea": _gitea,
    "spreadsheet": _spreadsheet,
    "google-sheets": _google_sheets,
}
_registered: dict[str, AdapterFactory] = {}


def register(key: str, factory: AdapterFactory) -> None:
    """Register an adapter at runtime (tests, embedding applications)."""
    _registered[key] = factory


def _plugins() -> dict[str, AdapterFactory]:
    found: dict[str, AdapterFactory] = {}
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        found[ep.name] = ep.load()
    return found


def factories() -> dict[str, AdapterFactory]:
    return {**_BUILTIN, **_plugins(), **_registered}


def known_trackers() -> set[str]:
    """Every tracker name team.yaml may use: catalog entries plus plugins."""
    return set(load_catalog()) | set(_plugins()) | set(_registered)


def build_adapter(project: Project, env: Mapping[str, str] | None = None) -> TrackerAdapter:
    env = os.environ if env is None else env
    if not project.tracker:
        raise AdapterConfigError("project.tracker is not set (several trackers: use build_tracker)")
    available = factories()
    if project.tracker in available:
        return available[project.tracker](project, env)
    entry = load_catalog().get(project.tracker)
    if entry is not None:
        where = f" (see {REPO_URL}/issues/{entry.issue})" if entry.issue else ""
        raise AdapterConfigError(
            f"Support for {entry.name} is {entry.status} but not built yet{where}. "
            "Contributions are very welcome, see docs/trackers.md."
        )
    raise AdapterConfigError(f"unknown tracker '{project.tracker}'")

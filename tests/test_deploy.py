"""The server setup in deploy/ stays valid and exposes only what it should."""

from pathlib import Path
from typing import Any

import yaml

from agentic_pm.cli import main

DEPLOY = Path(__file__).parents[1] / "deploy"


def compose() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((DEPLOY / "compose.yaml").read_text())
    return data


def test_team_template_validates() -> None:
    assert main(["validate", str(DEPLOY / "team.example.yaml")]) == 0


def test_template_talks_to_ollama_inside_the_network() -> None:
    team = yaml.safe_load((DEPLOY / "team.example.yaml").read_text())
    assert team["llm"]["base_url"] == "http://ollama:11434/v1"


def test_only_caddy_is_reachable_from_outside() -> None:
    services = compose()["services"]
    assert set(services) == {"agent", "ollama", "signal", "caddy"}
    assert "ports" not in services["agent"]
    assert "ports" not in services["ollama"]
    # The Signal API has no login: on the server itself only.
    assert all(str(p).startswith("127.0.0.1:") for p in services["signal"]["ports"])
    assert {str(p).split(":")[0] for p in services["caddy"]["ports"]} == {"80", "443"}


def test_signal_mode_supports_receiving() -> None:
    assert compose()["services"]["signal"]["environment"]["MODE"] in ("normal", "native")


def test_caddy_forwards_only_the_agents_public_paths() -> None:
    caddyfile = (DEPLOY / "Caddyfile").read_text()
    assert "@agent path /approve /webhooks/* /healthz" in caddyfile
    assert "respond 404" in caddyfile


def test_env_template_has_no_values_for_secrets() -> None:
    for line in (DEPLOY / ".env.example").read_text().splitlines():
        if line.startswith(("AGENT_PM_SIGNING_KEY=", "AGENT_PM_SMTP_PASSWORD=")) or (
            line.startswith("AGENT_PM_IMAP_PASSWORD=")
        ):
            assert line.endswith("="), line

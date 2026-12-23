"""A setting the manual documents must reach the app when it runs under Compose (#202).

Compose passes the app container only the variables its files name. A documented setting that
neither file names is silently ignored on the server, whatever the operator sets.
"""

import re
from pathlib import Path

import pytest
import yaml
from app.main import (
    DEFAULT_EQUITY_SAMPLE_INTERVAL_SECONDS,
    DEFAULT_RECONCILE_HALT_AFTER,
    DEFAULT_RECONCILE_INTERVAL_SECONDS,
    _equity_sample_interval,
    _reconcile_halt_after,
    _reconcile_interval,
)
from core.models import KillSwitchState
from core.reconnect import ReconnectSettings
from risk.kill_switch import KillSwitch

ROOT = Path(__file__).parents[1]
COMPOSE_FILES = (ROOT / "docker-compose.yml", ROOT / "deploy" / "docker-compose.vps.yml")
LIVE_OVERRIDE = ROOT / "docker-compose.live.yml"

# Documented, but never handed to a container: live activation is its own card (#13), and APP_ENV
# relaxes the database guard for tests and archives.
WITHHELD = {"LIVE_CONFIRMATION", "APP_ENV"}

# The documented settings Compose used to drop.
RESTORED = (
    "EQUITY_SAMPLE_INTERVAL_SECONDS",
    "LOG_LEVEL",
    "PAPER_RECONNECT_HEALTHY_SECONDS",
    "PAPER_RECONNECT_STORM_ALERT_INTERVAL_SECONDS",
    "PAPER_RECONNECT_STORM_THRESHOLD",
    "PAPER_RECONNECT_STORM_WINDOW_SECONDS",
    "RECONCILE_HALT_AFTER_UNAVAILABLE",
    "RECONCILE_INTERVAL_SECONDS",
    "STRATEGY_VERSION",
    "TRADING_KILL_SWITCH",
)

_REFERENCE = re.compile(r"\$\{(\w+)(?::-([^}]*)|:\?[^}]*)?\}")


def documented_settings() -> set[str]:
    """Every variable named in the first column of the manual's configuration reference."""

    manual = (ROOT / "docs" / "user-manual.md").read_text(encoding="utf-8")
    reference = re.split(r"(?m)^## ", manual.split("## Configuration reference", 1)[1], maxsplit=1)
    rows = [line.split("|")[1] for line in reference[0].splitlines() if line.startswith("| `")]
    return {name for row in rows for name in re.findall(r"`([A-Z][A-Z0-9_]+)`", row)}


def container_environment(**operator: str) -> dict[str, str]:
    """The app's environment on the VPS, given the values an operator put in the env file."""

    merged: dict[str, object] = {}
    for path in COMPOSE_FILES:
        services = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]
        merged.update(services["app"]["environment"])

    def value(match: re.Match[str]) -> str:
        name, default = match.groups()
        return operator.get(name) or default or ""

    return {name: _REFERENCE.sub(value, str(raw)) for name, raw in merged.items()}


def test_every_documented_setting_reaches_the_container() -> None:
    documented = documented_settings()

    # The table was found and read: these sit in differently shaped rows of it.
    assert {"TRADING_MODE", "ALERT_SMTP_PORT", *RESTORED} <= documented
    assert documented - WITHHELD - set(container_environment()) == set()


@pytest.mark.parametrize("name", RESTORED)
def test_an_operators_value_reaches_the_container(name: str) -> None:
    assert container_environment(**{name: "operator-value"}).get(name) == "operator-value"


@pytest.mark.parametrize("name", sorted(WITHHELD))
def test_a_withheld_setting_never_reaches_the_container(name: str) -> None:
    assert name not in container_environment(**{name: "operator-value"})


def test_unset_settings_leave_the_apps_own_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    environment = container_environment()
    for name in RESTORED:
        monkeypatch.setenv(name, environment[name])

    assert _reconcile_halt_after() == DEFAULT_RECONCILE_HALT_AFTER
    assert _reconcile_interval() == DEFAULT_RECONCILE_INTERVAL_SECONDS
    assert _equity_sample_interval() == DEFAULT_EQUITY_SAMPLE_INTERVAL_SECONDS
    # A blank here would refuse the start, so Compose has to supply the numbers.
    assert ReconnectSettings.from_env() == ReconnectSettings.from_env({})
    assert environment["LOG_LEVEL"] == "INFO"
    assert environment["STRATEGY_VERSION"] == "unknown"
    assert KillSwitch().sync_external_state() is KillSwitchState.RUNNING


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("paused", KillSwitchState.PAUSED),
        ("halted", KillSwitchState.HALTED),
        ("not-a-state", KillSwitchState.HALTED),
        ("running", KillSwitchState.RUNNING),
    ],
)
def test_the_environment_kill_switch_works_in_the_container(
    requested: str, expected: KillSwitchState
) -> None:
    environment = container_environment(TRADING_KILL_SWITCH=requested)

    assert environment.get("TRADING_KILL_SWITCH") == requested
    assert KillSwitch().sync_external_state(env=environment) is expected


def test_the_environment_kill_switch_cannot_rearm_a_halt() -> None:
    switch = KillSwitch()
    switch.trip("test halt")

    environment = container_environment(TRADING_KILL_SWITCH="running")

    assert switch.sync_external_state(env=environment) is KillSwitchState.HALTED


def test_only_the_opt_in_override_can_start_live() -> None:
    for path in COMPOSE_FILES:
        assert "LIVE_CONFIRMATION:" not in path.read_text(encoding="utf-8"), path.name
    override = LIVE_OVERRIDE.read_text(encoding="utf-8")
    # The override passes the confirmation through and never supplies it.
    assert "LIVE_CONFIRMATION: ${LIVE_CONFIRMATION:-}" in override
    assert "I_UNDERSTAND_LIVE_TRADING" not in override
    assert "LIVE_RUNTIME_ENABLED" not in override.split("services:")[1]
    # Live never shares paper's database, kill switch, or loss-limit state.
    assert "live-postgres-data:/var/lib/postgresql/data" in override
    assert "live-kill-switch-data:/var/lib/trader" in override

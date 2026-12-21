"""The nightly-backup failure alert that deploy/backup-postgres.sh asks the app to send."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from api.alerts import Alert, AlertRouter
from app import backup_alert
from app.backup_alert import CONDITION, REASONS, SEVERITY, build_alert, main

ROOT = Path(__file__).parents[1]


class RecordingSink:
    def __init__(self, *, fails: bool = False) -> None:
        self.alerts: list[Alert] = []
        self.fails = fails
        self.closed = False

    async def send(self, alert: Alert) -> None:
        if self.fails:
            raise RuntimeError("https://ntfy.example.test/private-topic refused the token")
        self.alerts.append(alert)

    async def close(self) -> None:
        self.closed = True


def test_every_reason_has_a_plain_warning_that_says_trading_is_unaffected() -> None:
    for reason in REASONS:
        alert = build_alert(reason, attempts=3)

        assert alert.condition == CONDITION == "backup_failed"
        assert alert.severity == SEVERITY == "warning"
        assert "Trading is not affected" in alert.message
        assert "earlier backups are untouched" in alert.message
        assert "{" not in alert.message and "}" not in alert.message


def test_changed_rows_message_says_how_many_tries_were_made() -> None:
    assert "on all 3 tries" in build_alert("rows_changed", attempts=3).message
    assert "on all 1 tries" not in build_alert("settings", attempts=1).message


def test_main_sends_one_alert_to_every_configured_destination(capsys) -> None:
    phone, email = RecordingSink(), RecordingSink()
    router = AlertRouter(phone_push=phone, email=email)

    status = main(["rows_changed", "--attempts", "3"], router=router)

    assert status == 0
    assert [len(phone.alerts), len(email.alerts)] == [1, 1]
    assert phone.alerts[0].condition == "backup_failed"
    assert "on all 3 tries" in phone.alerts[0].message
    assert phone.closed and email.closed
    assert capsys.readouterr().out.strip() == "backup alert sent to: phone_push, email"


def test_main_succeeds_when_one_destination_fails_and_names_only_the_destination(capsys) -> None:
    router = AlertRouter(phone_push=RecordingSink(fails=True), email=RecordingSink())

    status = main(["dump_failed"], router=router)

    captured = capsys.readouterr()
    assert status == 0
    assert captured.out.strip() == "backup alert sent to: email"
    assert captured.err.strip() == "backup alert failed for: phone_push"
    # The sink's own error text, which could carry a topic or token, is never printed.
    assert "private-topic" not in captured.out + captured.err


def test_main_fails_when_every_destination_fails_without_leaking_the_error(capsys) -> None:
    router = AlertRouter(phone_push=RecordingSink(fails=True))

    status = main(["upload_failed"], router=router)

    captured = capsys.readouterr()
    assert status == 4
    assert "every destination failed" in captured.err
    assert "private-topic" not in captured.out + captured.err


def test_main_says_so_when_no_destination_is_configured(capsys) -> None:
    status = main(["failed"], environ={})

    captured = capsys.readouterr()
    assert status == 3
    assert "no alert destination is configured" in captured.err
    assert captured.out == ""


def test_main_reports_invalid_alert_settings_without_printing_their_values(capsys) -> None:
    secret_url = "http://leaky.example.test/very-private-topic"

    status = main(["settings"], environ={"ALERT_NTFY_TOPIC_URL": secret_url})

    captured = capsys.readouterr()
    assert status == 2
    assert "ALERT_NTFY_TOPIC_URL must be an HTTPS topic URL" in captured.err
    assert "very-private-topic" not in captured.out + captured.err


def test_main_builds_its_destinations_from_the_container_environment(monkeypatch, capsys) -> None:
    phone = RecordingSink()
    seen: dict[str, str] = {}

    def fake_build(environ):
        seen.update(environ)
        return AlertRouter(phone_push=phone)

    monkeypatch.setenv("ALERT_NTFY_TOPIC_URL", "https://ntfy.example.test/topic")
    monkeypatch.setattr(backup_alert, "build_alert_router", fake_build)

    assert main(["encrypt_failed"]) == 0
    assert seen["ALERT_NTFY_TOPIC_URL"] == "https://ntfy.example.test/topic"
    assert phone.alerts[0].message.startswith("The nightly database backup failed")
    capsys.readouterr()


@pytest.mark.parametrize("arguments", [[], ["no_such_reason"], ["failed", "--attempts", "0"]])
def test_main_rejects_an_unknown_reason_or_a_bad_attempt_count(arguments, capsys) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(arguments, router=AlertRouter(phone_push=RecordingSink()))

    assert stopped.value.code == 2
    capsys.readouterr()


@pytest.mark.parametrize("attempts", ["100", "-1", "three", "1.5"])
def test_main_bounds_the_attempt_count(attempts, capsys) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["rows_changed", "--attempts", attempts], router=AlertRouter())

    assert stopped.value.code == 2
    capsys.readouterr()


def test_the_command_runs_as_a_module_the_way_the_backup_script_calls_it() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "app.backup_alert", "rows_changed", "--attempts", "3"],
        cwd=ROOT,
        env={k: v for k, v in os.environ.items() if not k.startswith("ALERT_")},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 3, result.stderr
    assert "no alert destination is configured" in result.stderr

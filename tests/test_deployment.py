import asyncio
import io
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
import yaml
from api.controls import REARM_CHECKLIST
from api.system_events import (
    DISCONNECT_EVENT,
    GAP_FILL_EVENT,
    HEARTBEAT_EVENT,
    RESTART_EVENT,
)
from core.models import KillSwitchState

from tests.operator_support import journaled_app
from tests.test_diagnostics_report import RoundingVenue, diagnostics_app

ROOT = Path(__file__).parents[1]
SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(SH is None, reason="POSIX sh is required to execute deploy scripts")

MANIFEST = [
    "alembic_version=0005_risk_decisions",
    "signals=3",
    "risk_decisions=3",
    "orders=2",
    "fills=4",
    "system_events=0",
    "audit_notes=0",
    "market_candles=0",
    "portfolio_snapshots=1",
    "positions_snapshot=1",
    "balances_snapshot=2",
    "equity_curve=1",
    "discrepancies=0",
]

# The drill also counts restart and heartbeat events apart from the other system events.
DRILL_COUNTS = [*MANIFEST, "restart_events=0", "heartbeat_events=0"]

# A moment that is exactly on a five-minute mark; the backup script's clock starts 100 s past it,
# inside the quiet part of the bucket.
FIVE_MINUTE_MARK = 1_700_000_100

# Stubs stand in for the host tools. They record calls and never touch a real
# database, encryption key, or remote.
STUBS = {
    "docker": """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
case "$*" in
  *"python -m app.backup_alert"*) exit "${FAKE_ALERT_STATUS:-0}" ;;
  *pg_dump*)
    [ -z "${FAKE_DUMP_FAILS:-}" ] || exit 1
    dumps=$(cat "$STUB_DIR/dump-calls" 2>/dev/null || echo 0)
    dumps=$((dumps + 1))
    echo "$dumps" > "$STUB_DIR/dump-calls"
    if [ -n "${FAKE_DUMP_SECONDS:-}" ]; then
      now=$(cat "$STUB_DIR/clock")
      echo $((now + FAKE_DUMP_SECONDS)) > "$STUB_DIR/clock"
    fi
    if [ -n "${FAKE_NUMBER_DUMPS:-}" ]; then
      printf 'PGDMP-plain-dump-%s' "$dumps"
    else
      printf 'PGDMP-plain-dump'
    fi ;;
  *psql*)
    count=$(cat "$STUB_DIR/psql-calls" 2>/dev/null || echo 0)
    count=$((count + 1))
    echo "$count" > "$STUB_DIR/psql-calls"
    # Odd calls are the counts taken before a dump and even calls the counts taken after it.
    # FAKE_MANIFEST_AFTER changes the after-count of the first FAKE_CHANGING_ATTEMPTS attempts.
    attempt=$(((count + 1) / 2))
    if [ $((count % 2)) -eq 0 ] && [ -n "${FAKE_MANIFEST_AFTER:-}" ] \\
        && [ "$attempt" -le "${FAKE_CHANGING_ATTEMPTS:-99}" ]; then
      printf '%s\\n' "$FAKE_MANIFEST_AFTER"
    else
      printf '%s\\n' "$FAKE_MANIFEST"
    fi ;;
esac
""",
    # The clock the backup script reads with `date -u +%s`, in seconds. `sleep` advances it
    # instead of waiting, so the retry and quiet-moment logic runs in no time.
    "date": """#!/bin/sh
if [ "${2:-}" = "+%s" ]; then
  [ -f "$STUB_DIR/clock" ] || echo "$FAKE_CLOCK_START" > "$STUB_DIR/clock"
  cat "$STUB_DIR/clock"
  exit 0
fi
for real in /usr/bin/date /bin/date; do
  [ -x "$real" ] && exec "$real" "$@"
done
exit 127
""",
    "sleep": """#!/bin/sh
echo "sleep $1" >> "$STUB_LOG"
[ -f "$STUB_DIR/clock" ] || echo "$FAKE_CLOCK_START" > "$STUB_DIR/clock"
now=$(cat "$STUB_DIR/clock")
echo $((now + $1)) > "$STUB_DIR/clock"
""",
    "age": """#!/bin/sh
echo "age $*" >> "$STUB_LOG"
[ -z "${FAKE_AGE_FAILS:-}" ] || exit 1
decrypt=0; out=""
while [ $# -gt 1 ]; do
  case "$1" in
    --decrypt) decrypt=1; shift ;;
    --output) out=$2; shift 2 ;;
    --recipient|--identity) shift 2 ;;
    *) shift ;;
  esac
done
if [ "$decrypt" = 1 ]; then
  sed '1d' "$1" > "$out"
else
  { echo AGE-ENCRYPTED; cat "$1"; } > "$out"
fi
""",
    "rclone": """#!/bin/sh
echo "rclone $*" >> "$STUB_LOG"
[ -z "${FAKE_RCLONE_FAILS:-}" ] || exit 1
""",
    "pg_restore": """#!/bin/sh
echo "pg_restore $*" >> "$STUB_LOG"
if [ "${1:-}" = --version ] && [ "${FAKE_CLIENT_VERSION:-}" != none ]; then
  echo "pg_restore (PostgreSQL) ${FAKE_CLIENT_VERSION:-16.4}"
fi
""",
    "psql": """#!/bin/sh
echo "psql $*" >> "$STUB_LOG"
case "$*" in
  *server_version_num*) echo "${FAKE_SERVER_VERSION_NUM:-160004}" ;;
  *) printf '%s\\n' "$FAKE_RESTORED" ;;
esac
""",
}

# `docker run IMAGE sh -c SCRIPT` as the restore script uses it to run a matching client: the
# stub records the line, keeps what arrives on stdin, and answers for pg_restore or psql.
RESTORE_DOCKER_STUB = """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
if [ "$1" = version ]; then
  [ -z "${FAKE_NO_DOCKER:-}" ]
  exit $?
fi
case "$*" in
  *pg_restore*)
    cat > "$STUB_DIR/container-stdin"
    if [ -n "${FAKE_CONTAINER_RESTORE_FAILS:-}" ]; then
      echo "pg_restore: error: simulated failure" >&2
      exit 1
    fi ;;
  *psql*) printf '%s\\n' "$FAKE_RESTORED" ;;
esac
"""


def stub_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        path = bin_dir / name
        path.write_text(body, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"DATABASE_URL", "BACKUP_REMOTE", "AGE_RECIPIENT"}
    }
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        STUB_DIR=str(tmp_path),
        STUB_LOG=str(tmp_path / "calls.log"),
        TMPDIR=str(tmp_path),
        FAKE_MANIFEST="\n".join(reversed(MANIFEST)),
        FAKE_CLOCK_START=str(FIVE_MINUTE_MARK + 100),
    )
    env.update(extra)
    return env


def run_script(name: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    assert SH is not None
    return subprocess.run(
        [SH, str(ROOT / "deploy" / name), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def backup(tmp_path: Path, **extra: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    backup_dir = tmp_path / "backups"
    env = stub_env(
        tmp_path,
        BACKUP_REMOTE="remote:trader/",
        AGE_RECIPIENT="age1examplerecipient",
        BACKUP_DIR=str(backup_dir),
        COMPOSE_PROJECT_DIR=str(tmp_path / "project"),
        **extra,
    )
    return run_script("backup-postgres.sh", env), backup_dir


def test_container_runs_migrations_before_application() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    entrypoint = (ROOT / "deploy" / "entrypoint.sh").read_text()

    assert 'ENTRYPOINT ["/usr/local/bin/trading-service-entrypoint"]' in dockerfile
    assert "alembic upgrade head" in entrypoint
    assert 'exec "$@"' in entrypoint
    assert "set -x" not in entrypoint


def test_vps_compose_requires_runtime_secrets_and_persists_state() -> None:
    compose = (ROOT / "deploy" / "docker-compose.vps.yml").read_text()
    base_compose = (ROOT / "docker-compose.yml").read_text()

    assert "POSTGRES_PASSWORD:?" in compose
    assert "DATABASE_URL:?" in compose
    assert "OPERATOR_TOKEN:?" in compose
    assert "BROKER_PROVIDER" in compose
    assert "COINBASE_PRIVATE_KEY" in compose
    assert "KILL_SWITCH_FILE: /var/lib/trader/kill-switch.json" in compose
    assert "LOSS_STATE_FILE: /var/lib/trader/loss-limits.json" in compose
    assert "PAPER_RUNTIME_ENABLED: ${PAPER_RUNTIME_ENABLED:-1}" in compose
    assert "ALERT_NTFY_TOPIC_URL" in compose
    assert "ALERT_SMTP_PASSWORD" in compose
    assert "kill-switch-data" in base_compose
    assert "postgres-data" in base_compose
    assert "restart: unless-stopped" in base_compose
    assert "pg_isready -U $${POSTGRES_USER} -d $${POSTGRES_DB}" in base_compose


def test_backup_unit_gives_rclone_readable_config_under_hardening() -> None:
    unit = (ROOT / "deploy" / "systemd" / "crypto-trader-backup.service").read_text()

    assert "ProtectHome=true" in unit
    assert "Environment=RCLONE_CONFIG=/etc/crypto-trader/rclone.conf" in unit
    assert "CacheDirectory=crypto-trader-backup" in unit
    assert "RCLONE_CACHE_DIR=/var/cache/crypto-trader-backup/" in unit
    assert "ExecStart=/opt/algorithmic-crypto-trader/deploy/backup-postgres.sh" in unit


def test_backup_covers_every_table_the_restore_requires() -> None:
    backup_tables = re.search(
        r"^tables='([^']+)'", (ROOT / "deploy" / "backup-postgres.sh").read_text(), re.MULTILINE
    )
    required = re.search(
        r"^required_tables='([^']+)'",
        (ROOT / "deploy" / "restore-verify-postgres.sh").read_text(),
        re.MULTILINE,
    )

    assert backup_tables is not None and required is not None
    assert set(required.group(1).split()) <= set(backup_tables.group(1).split())
    for table in (
        "portfolio_snapshots",
        "system_events",
        "audit_notes",
        "market_candles",
        "risk_decisions",
    ):
        assert table in backup_tables.group(1).split()
    for script in ("backup-postgres.sh", "restore-verify-postgres.sh"):
        assert "set -x" not in (ROOT / "deploy" / script).read_text()


def test_drill_counts_every_backed_up_table() -> None:
    backup_tables = re.search(
        r"^tables='([^']+)'", (ROOT / "deploy" / "backup-postgres.sh").read_text(), re.MULTILINE
    )
    drill_tables = re.findall(
        r"count\(\*\) FROM (\w+)(?: WHERE [^;\n]+)?;?$",
        (ROOT / "deploy" / "drill.sh").read_text(),
        re.MULTILINE,
    )

    assert backup_tables is not None
    assert set(drill_tables) == set(backup_tables.group(1).split())


@needs_sh
def test_backup_dumps_inside_db_container_and_ships_only_encrypted_artifacts(tmp_path) -> None:
    result, backup_dir = backup(tmp_path)

    assert result.returncode == 0, result.stderr
    names = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert names["encrypted_backup"].endswith(".dump.age")
    assert names["encrypted_manifest"].endswith(".manifest.age")
    assert sorted(path.name for path in backup_dir.iterdir()) == sorted(names.values())
    for path in backup_dir.iterdir():
        assert path.read_text().startswith("AGE-ENCRYPTED")

    calls = (tmp_path / "calls.log").read_text()
    assert "exec -T db sh -c pg_dump" in calls
    # Credentials come from the container environment; no connection URL leaves the host.
    assert '--username="$POSTGRES_USER" --dbname="$POSTGRES_DB"' in calls
    assert "postgresql" not in calls
    shipped = [line for line in calls.splitlines() if line.startswith("rclone")]
    assert shipped == [
        f"rclone copyto --immutable {backup_dir}/{name} remote:trader/{name}"
        for name in (names["encrypted_backup"], names["encrypted_manifest"])
    ]
    # A first attempt that matches needs no retry, no wait, and no alert.
    assert "sleep" not in calls and "backup_alert" not in calls
    assert "retry" not in result.stderr and "attempt" not in result.stderr


CHANGED = "\n".join(line.replace("orders=2", "orders=3") for line in MANIFEST)


def call_lines(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def sleeps(tmp_path: Path) -> list[str]:
    return [line for line in call_lines(tmp_path) if line.startswith("sleep ")]


def count_calls(tmp_path: Path, needle: str) -> int:
    return sum(needle in line for line in call_lines(tmp_path))


def alert_calls(tmp_path: Path) -> list[str]:
    return [line for line in call_lines(tmp_path) if "app.backup_alert" in line]


def test_five_minute_mark_constant_is_on_a_mark() -> None:
    assert FIVE_MINUTE_MARK % 300 == 0


@needs_sh
def test_backup_retries_a_discarded_dump_and_keeps_only_the_one_that_matches(tmp_path) -> None:
    result, backup_dir = backup(
        tmp_path,
        FAKE_MANIFEST_AFTER=CHANGED,
        FAKE_CHANGING_ATTEMPTS="2",
        FAKE_NUMBER_DUMPS="1",
    )

    assert result.returncode == 0, result.stderr
    # Three dumps were taken and the first two were thrown away.
    assert count_calls(tmp_path, "pg_dump") == 3
    assert "attempt 1 of 3" in result.stderr and "attempt 2 of 3" in result.stderr
    # Each retry waits 90 s. The second one lands past the quiet part of the bucket
    # (100 + 90 + 90 = 280 s), so it also waits for the next quiet moment (80 s).
    assert sleeps(tmp_path) == ["sleep 90", "sleep 90", "sleep 80"]
    names = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert sorted(path.name for path in backup_dir.iterdir()) == sorted(names.values())
    # Only the third dump, whose counts matched, was encrypted and shipped.
    assert (backup_dir / names["encrypted_backup"]).read_text() == (
        "AGE-ENCRYPTED\nPGDMP-plain-dump-3"
    )
    assert count_calls(tmp_path, "rclone copyto") == 2
    assert alert_calls(tmp_path) == []


@needs_sh
def test_backup_gives_up_after_the_last_attempt_keeps_nothing_and_alerts_once(tmp_path) -> None:
    result, backup_dir = backup(tmp_path, FAKE_MANIFEST_AFTER=CHANGED)

    assert result.returncode == 1
    assert count_calls(tmp_path, "pg_dump") == 3
    assert "row counts changed during pg_dump on all 3 attempts" in result.stderr
    assert "nothing kept or uploaded" in result.stderr
    calls = "\n".join(call_lines(tmp_path))
    assert "rclone" not in calls and "age " not in calls
    assert list(backup_dir.iterdir()) == []
    assert sleeps(tmp_path)[:2] == ["sleep 90", "sleep 90"]
    # One alert, sent from the app container, which holds the alert settings.
    assert len(alert_calls(tmp_path)) == 1
    assert alert_calls(tmp_path)[0].endswith(
        "exec -T app python -m app.backup_alert rows_changed --attempts 3"
    )
    assert "backup failure alert sent" in result.stderr


@needs_sh
def test_backup_attempts_are_bounded_by_the_setting(tmp_path) -> None:
    result, backup_dir = backup(tmp_path, FAKE_MANIFEST_AFTER=CHANGED, BACKUP_MAX_ATTEMPTS="1")

    assert result.returncode == 1
    assert count_calls(tmp_path, "pg_dump") == 1
    assert sleeps(tmp_path) == []
    assert alert_calls(tmp_path)[0].endswith("rows_changed --attempts 1")
    assert list(backup_dir.iterdir()) == []

    other = tmp_path / "five"
    other.mkdir()
    result, _ = backup(other, FAKE_MANIFEST_AFTER=CHANGED, BACKUP_MAX_ATTEMPTS="5")
    assert result.returncode == 1
    assert count_calls(other, "pg_dump") == 5


@needs_sh
def test_backup_exit_status_survives_an_alert_that_cannot_be_sent(tmp_path) -> None:
    result, backup_dir = backup(tmp_path, FAKE_MANIFEST_AFTER=CHANGED, FAKE_ALERT_STATUS="3")

    assert result.returncode == 1
    assert "backup failure alert could not be delivered" in result.stderr
    assert "backup failure alert sent" not in result.stderr
    assert list(backup_dir.iterdir()) == []


@needs_sh
def test_backup_retry_realigns_after_a_slow_dump(tmp_path) -> None:
    # The first dump starts 100 s past a mark and takes 150 s, so the retry delay ends 40 s
    # past the next mark: 20 s short of the quiet part, which the script waits out.
    result, _ = backup(
        tmp_path,
        FAKE_MANIFEST_AFTER=CHANGED,
        FAKE_CHANGING_ATTEMPTS="1",
        FAKE_DUMP_SECONDS="150",
    )

    assert result.returncode == 0, result.stderr
    assert sleeps(tmp_path) == ["sleep 90", "sleep 20"]


@needs_sh
@pytest.mark.parametrize(
    ("offset", "expected"),
    [
        (0, ["sleep 60"]),
        (10, ["sleep 50"]),
        (59, ["sleep 1"]),
        (60, []),
        (150, []),
        (209, []),
        (210, ["sleep 150"]),
        (250, ["sleep 110"]),
        (299, ["sleep 61"]),
    ],
)
def test_backup_starts_only_in_the_quiet_part_of_the_five_minute_bucket(
    tmp_path, offset: int, expected: list[str]
) -> None:
    result, _ = backup(tmp_path, FAKE_CLOCK_START=str(FIVE_MINUTE_MARK + offset))

    assert result.returncode == 0, result.stderr
    assert sleeps(tmp_path) == expected
    if expected:
        # The wait comes before the first database call, not after it.
        assert call_lines(tmp_path)[0] == expected[0]
        assert "waiting" in result.stderr
    assert len(alert_calls(tmp_path)) == 0


@needs_sh
def test_backup_quiet_window_can_be_turned_off_for_a_stack_that_does_not_trade(tmp_path) -> None:
    result, _ = backup(
        tmp_path,
        FAKE_CLOCK_START=str(FIVE_MINUTE_MARK + 5),
        BACKUP_QUIET_START_SECONDS="0",
        BACKUP_QUIET_END_SECONDS="300",
    )

    assert result.returncode == 0, result.stderr
    assert sleeps(tmp_path) == []


@needs_sh
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ({"FAKE_DUMP_FAILS": "1"}, "dump_failed"),
        ({"FAKE_AGE_FAILS": "1"}, "encrypt_failed"),
        ({"FAKE_RCLONE_FAILS": "1"}, "upload_failed"),
    ],
)
def test_backup_alerts_when_any_other_step_fails_and_does_not_retry_it(
    tmp_path, failure: dict[str, str], reason: str
) -> None:
    result, _ = backup(tmp_path, **failure)

    assert result.returncode != 0
    assert len(alert_calls(tmp_path)) == 1
    assert alert_calls(tmp_path)[0].endswith(f"app.backup_alert {reason} --attempts 1")
    assert sleeps(tmp_path) == []
    assert count_calls(tmp_path, "pg_dump") <= 1
    # No plaintext dump is left behind, whichever step failed.
    leftovers = [
        path
        for path in (tmp_path / "backups").iterdir()
        if path.name.endswith((".plain", ".before", ".after"))
    ]
    assert leftovers == []


@needs_sh
@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("BACKUP_MAX_ATTEMPTS", "0"),
        ("BACKUP_MAX_ATTEMPTS", "6"),
        ("BACKUP_MAX_ATTEMPTS", "three"),
        ("BACKUP_MAX_ATTEMPTS", "-1"),
        ("BACKUP_MAX_ATTEMPTS", "99999999999999999999"),
        ("BACKUP_RETRY_DELAY_SECONDS", "9"),
        ("BACKUP_RETRY_DELAY_SECONDS", "601"),
        ("BACKUP_QUIET_START_SECONDS", "300"),
        ("BACKUP_QUIET_END_SECONDS", "0"),
        ("BACKUP_QUIET_END_SECONDS", "301"),
    ],
)
def test_backup_rejects_an_out_of_range_setting_before_any_dump(
    tmp_path, setting: str, value: str
) -> None:
    result, backup_dir = backup(tmp_path, **{setting: value})

    assert result.returncode == 2
    assert not backup_dir.exists()
    assert setting in result.stderr
    calls = "\n".join(call_lines(tmp_path))
    assert "pg_dump" not in calls and "psql" not in calls
    assert "age " not in calls and "rclone" not in calls and "sleep" not in calls
    assert alert_calls(tmp_path)[0].endswith("app.backup_alert settings --attempts 1")


@needs_sh
def test_backup_rejects_a_quiet_window_that_ends_before_it_starts(tmp_path) -> None:
    result, _ = backup(tmp_path, BACKUP_QUIET_START_SECONDS="120", BACKUP_QUIET_END_SECONDS="120")

    assert result.returncode == 2
    assert "BACKUP_QUIET_START_SECONDS must be less than BACKUP_QUIET_END_SECONDS" in result.stderr
    assert count_calls(tmp_path, "pg_dump") == 0


@needs_sh
def test_backup_refuses_to_run_without_encryption_recipient(tmp_path) -> None:
    env = stub_env(tmp_path, BACKUP_REMOTE="remote:trader", BACKUP_DIR=str(tmp_path / "b"))

    result = run_script("backup-postgres.sh", env)

    assert result.returncode == 2
    assert "AGE_RECIPIENT" in result.stderr
    calls = "\n".join(call_lines(tmp_path))
    assert "pg_dump" not in calls and "psql" not in calls and "rclone" not in calls
    # A missing setting is a failed run too: it is reported rather than left silent.
    assert len(alert_calls(tmp_path)) == 1
    assert alert_calls(tmp_path)[0].endswith("app.backup_alert settings --attempts 1")


@needs_sh
def test_backup_refuses_to_run_without_a_destination(tmp_path) -> None:
    env = stub_env(tmp_path, AGE_RECIPIENT="age1examplerecipient", BACKUP_DIR=str(tmp_path / "b"))

    result = run_script("backup-postgres.sh", env)

    assert result.returncode == 2
    assert "BACKUP_REMOTE" in result.stderr
    assert count_calls(tmp_path, "pg_dump") == 0 and count_calls(tmp_path, "rclone") == 0


def test_backup_script_never_reads_an_alert_setting() -> None:
    # The alert is sent from inside the app container, which already holds the settings, so
    # the host script, its systemd unit and backup.env never carry a topic, token or address.
    script = (ROOT / "deploy" / "backup-postgres.sh").read_text()
    unit = (ROOT / "deploy" / "systemd" / "crypto-trader-backup.service").read_text()

    assert "ALERT_" not in script and "ALERT_" not in unit
    assert "SMTP" not in script and "NTFY" not in script.upper().replace("ALERT_NTFY", "")
    assert "exec -T app python -m app.backup_alert" in script


def encrypted_artifacts(tmp_path: Path, manifest: list[str]) -> tuple[Path, Path]:
    result, backup_dir = backup(tmp_path, FAKE_MANIFEST="\n".join(manifest))
    assert result.returncode == 0, result.stderr
    (tmp_path / "calls.log").unlink()
    dump = next(backup_dir.glob("*.dump.age"))
    manifest = next(backup_dir.glob("*.manifest.age"))
    return dump, manifest


def restore(
    tmp_path: Path,
    restored: list[str],
    manifest_lines: list[str] = MANIFEST,
    **extra: str,
) -> subprocess.CompletedProcess[str]:
    dump, manifest = encrypted_artifacts(tmp_path, manifest_lines)
    restore_dir = tmp_path / "restore"
    restore_dir.mkdir()
    env = stub_env(
        restore_dir,
        AGE_IDENTITY_FILE=str(tmp_path / "identity.txt"),
        SCRATCH_DATABASE_URL="postgresql://restore@127.0.0.1:5433/trader_restore",
        FAKE_RESTORED="\n".join(restored),
        **extra,
    )
    docker = restore_dir / "bin" / "docker"
    docker.write_text(RESTORE_DOCKER_STUB, encoding="utf-8", newline="\n")
    docker.chmod(0o755)
    return run_script("restore-verify-postgres.sh", env, str(dump), str(manifest))


def restore_calls(tmp_path: Path) -> list[str]:
    return (tmp_path / "restore" / "calls.log").read_text().splitlines()


@needs_sh
def test_restore_verifies_row_counts_against_backup_manifest(tmp_path) -> None:
    result = restore(tmp_path, MANIFEST)

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[-1] == "restore_verified=1"
    assert "verified orders=2" in lines
    assert "verified alembic_version=0005_risk_decisions" in lines
    assert "restore@" not in result.stdout + result.stderr
    calls = (tmp_path / "restore" / "calls.log").read_text()
    assert "pg_restore --clean --if-exists --exit-on-error --no-owner" in calls
    # The local client is the same major version as the database, so no container is needed.
    assert not any(line.startswith("docker") for line in restore_calls(tmp_path))
    leftovers = [path for path in (tmp_path / "restore").iterdir() if "trader-restore" in path.name]
    assert leftovers == []


@needs_sh
@pytest.mark.parametrize(
    "restored",
    [
        [line.replace("fills=4", "fills=3") for line in MANIFEST],
        [line for line in MANIFEST if not line.startswith("discrepancies")],
        [line.replace("0005_risk", "0004_risk") for line in MANIFEST],
    ],
    ids=["row-count", "missing-table", "migration-version"],
)
def test_restore_rejects_contents_that_differ_from_manifest(tmp_path, restored) -> None:
    result = restore(tmp_path, restored)

    assert result.returncode != 0
    assert "restore_verified" not in result.stdout
    assert "do not match" in result.stderr


def container_runs(tmp_path: Path) -> list[str]:
    return [line for line in restore_calls(tmp_path) if line.startswith("docker run")]


@needs_sh
@pytest.mark.parametrize(
    ("client", "server_num", "image"),
    [
        ("18.6", "160004", "postgres:16-alpine"),
        ("17.2", "160015", "postgres:16-alpine"),
        ("16.4", "170002", "postgres:17-alpine"),
        ("none", "160004", "postgres:16-alpine"),
    ],
    ids=["newer-client", "client-17", "newer-server", "no-local-client"],
)
def test_restore_runs_a_matching_client_from_the_database_image_when_the_local_one_differs(
    tmp_path, client, server_num, image
) -> None:
    result = restore(
        tmp_path, MANIFEST, FAKE_CLIENT_VERSION=client, FAKE_SERVER_VERSION_NUM=server_num
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "restore_verified=1"
    assert "verified orders=2" in result.stdout.splitlines()
    calls = restore_calls(tmp_path)
    runs = container_runs(tmp_path)
    # One run restores the dump and one counts the rows, both from the server's major version.
    assert len(runs) == 2
    for line in runs:
        assert "--rm" in line and "--network host" in line and "-e SCRATCH_DATABASE_URL" in line
        assert f" {image} sh -c " in line
    assert "pg_restore --clean --if-exists --exit-on-error --no-owner" in runs[0]
    assert "psql" in runs[1] and "ON_ERROR_STOP=1" in runs[1]
    # The local pg_restore only reports its version, and the local psql only reads the server's.
    assert [line for line in calls if line.startswith("pg_restore")] == ["pg_restore --version"]
    assert [line for line in calls if line.startswith("psql")] == [
        "psql --dbname=postgresql://restore@127.0.0.1:5433/trader_restore --no-psqlrc "
        "--tuples-only --no-align --command=SHOW server_version_num"
    ]
    # The dump travels on stdin, and the URL reaches the container through its environment only.
    assert (tmp_path / "restore" / "container-stdin").read_text() == "PGDMP-plain-dump"
    assert "restore@" not in "\n".join(runs) and "postgresql://" not in "\n".join(runs)
    assert "restore@" not in result.stdout + result.stderr


@needs_sh
def test_restore_through_the_matching_client_still_rejects_contents_that_differ(tmp_path) -> None:
    drifted = [line.replace("fills=4", "fills=3") for line in MANIFEST]

    result = restore(tmp_path, drifted, FAKE_CLIENT_VERSION="18.6")

    assert result.returncode != 0
    assert "restore_verified" not in result.stdout
    assert "do not match" in result.stderr


@needs_sh
def test_restore_through_the_matching_client_fails_when_the_restore_fails(tmp_path) -> None:
    result = restore(
        tmp_path, MANIFEST, FAKE_CLIENT_VERSION="18.6", FAKE_CONTAINER_RESTORE_FAILS="1"
    )

    assert result.returncode != 0
    assert "restore_verified" not in result.stdout
    assert "simulated failure" in result.stderr
    # Nothing was counted after the failed restore.
    assert len(container_runs(tmp_path)) == 1


@needs_sh
@pytest.mark.parametrize("client", ["18.6", "none"], ids=["newer-client", "no-local-client"])
def test_restore_refuses_a_mismatched_client_when_docker_is_unavailable(tmp_path, client) -> None:
    result = restore(tmp_path, MANIFEST, FAKE_CLIENT_VERSION=client, FAKE_NO_DOCKER="1")

    assert result.returncode != 0
    assert "restore_verified" not in result.stdout
    shown = "missing" if client == "none" else client.split(".")[0]
    assert f"pg_restore is PostgreSQL {shown} but the scratch database is PostgreSQL 16" in (
        result.stderr
    )
    assert "install the PostgreSQL 16 client tools, or Docker" in result.stderr
    assert "restore@" not in result.stdout + result.stderr
    # It stopped before touching the database.
    assert not any(line.startswith("pg_restore --clean") for line in restore_calls(tmp_path))
    assert container_runs(tmp_path) == []


@needs_sh
@pytest.mark.parametrize("server_num", ["", "not-a-number", "16.4"])
def test_restore_fails_closed_when_the_database_version_cannot_be_read(
    tmp_path, server_num
) -> None:
    result = restore(tmp_path, MANIFEST, FAKE_SERVER_VERSION_NUM=server_num or " ")

    assert result.returncode != 0
    assert "restore_verified" not in result.stdout
    assert "could not read the scratch database's PostgreSQL version" in result.stderr
    assert "restore@" not in result.stdout + result.stderr
    assert not any(
        line.startswith(("pg_restore --clean", "docker run")) for line in restore_calls(tmp_path)
    )


DRILL_DOCKER_STUB = """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
state_file="$STUB_DIR/kill-switch"
[ -f "$state_file" ] || echo running > "$state_file"
case "$1" in
  inspect) echo healthy; exit 0 ;;
  volume) printf 'trader_postgres-data\ntrader_kill-switch-data\n'; exit 0 ;;
esac
shift
while [ $# -gt 0 ]; do
  case "$1" in
    --project-directory|-f|--env-file) shift 2 ;;
    *) break ;;
  esac
done
case "$1" in
  ps) echo container-id ;;
  logs) echo '{"message": "startup recovery no_broker: clean (kill switch running)"}' ;;
  exec)
    if [ "$3" = db ]; then
      # Each count the drill takes is the next numbered call; counts.N.txt answers call N and
      # counts.txt answers every other call, so a test can change the rows between two counts.
      call=$(cat "$STUB_DIR/counts-calls" 2>/dev/null || echo 0)
      call=$((call + 1))
      echo "$call" > "$STUB_DIR/counts-calls"
      if [ -f "$STUB_DIR/counts.$call.txt" ]; then cat "$STUB_DIR/counts.$call.txt"
      else cat "$STUB_DIR/counts.txt"; fi
      exit 0
    fi
    case "$7 $8" in
      "GET /operator/kill-switch") cat "$state_file" ;;
      "POST /operator/pause")
        [ "$(cat "$state_file")" = halted ] || echo paused > "$state_file"; cat "$state_file" ;;
      "POST /operator/rearm")
        [ -z "${FAKE_REARM_REFUSED:-}" ] || exit 1
        echo "$9" > "$STUB_DIR/rearm-role"
        shift 6; printf '%s\\n' "$@" > "$STUB_DIR/rearm-args"
        echo running > "$state_file"; echo running ;;
      "GET /operator/state") echo "${FAKE_RECOVERY:-no_broker}" ;;
      "GET /operator/diagnostics?limit="*)
        [ -z "${FAKE_DIAGNOSE_DOWN:-}" ] || exit 1
        printf '%s\\n' "$8" > "$STUB_DIR/diagnose-path"
        printf '%s\\n' "$FAKE_DIAGNOSTICS" ;;
    esac ;;
esac
"""


def drill_env(
    tmp_path: Path, mode: str = "paper", scope: str = "none", **extra: str
) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(DRILL_DOCKER_STUB, encoding="utf-8", newline="\n")
    docker.chmod(0o755)
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text(
        f"TRADING_MODE={mode}\nCREDENTIAL_SCOPE={scope}\nOPERATOR_TOKEN=never-printed\n",
        encoding="utf-8",
    )
    (tmp_path / "counts.txt").write_text(
        "\n".join(DRILL_COUNTS) + "\n", encoding="utf-8", newline="\n"
    )
    env = dict(os.environ)
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        STUB_DIR=str(tmp_path),
        STUB_LOG=str(tmp_path / "calls.log"),
        COMPOSE_PROJECT_DIR=str(project),
        DRILL_STATE_DIR=str(tmp_path / "state"),
    )
    env.update(extra)
    return env


def drill_api_code() -> str:
    script = (ROOT / "deploy" / "drill.sh").read_text()
    return script.split("python -c '", 1)[1].split('\' "$@"', 1)[0]


def test_drill_api_helper_is_valid_python() -> None:
    code = drill_api_code()

    compile(code, "drill-api", "exec")
    assert "OPERATOR_ADMIN_TOKEN" in code
    assert "print(token" not in code


@needs_sh
def test_drill_restart_and_reboot_phases_pass_and_restore_kill_switch(tmp_path) -> None:
    env = drill_env(tmp_path)

    before = run_script("drill.sh", env, "before-reboot")
    after = run_script("drill.sh", env, "after-reboot")

    assert before.returncode == 0, before.stdout + before.stderr
    assert "RESULT before-reboot: PASS" in before.stdout
    assert "CHECK app-restart-kill-switch: PASS state=paused" in before.stdout
    assert after.returncode == 0, after.stdout + after.stderr
    assert "CHECK reboot-rows: PASS row counts unchanged" in after.stdout
    assert "CHECK rearm: PASS state=running" in after.stdout
    assert "INFO kill switch left running (was running before the drill)" in after.stdout
    assert (tmp_path / "rearm-role").read_text().strip() == "admin"
    assert "never-printed" not in before.stdout + after.stdout + before.stderr + after.stderr


@needs_sh
def test_drill_rearm_passes_the_servers_review(tmp_path, monkeypatch, capsys) -> None:
    env = drill_env(tmp_path)
    assert run_script("drill.sh", env, "before-reboot").returncode == 0
    after = run_script("drill.sh", env, "after-reboot")
    assert "CHECK rearm: PASS state=running" in after.stdout
    args = (tmp_path / "rearm-args").read_text(encoding="utf-8").splitlines()
    assert args[:4] == ["POST", "/operator/rearm", "admin", "state"]
    assert {pair.split("=", 1)[1] for pair in args if pair.startswith("checklist=")} == {
        key for key, _ in REARM_CHECKLIST
    }

    # Run the drill's own request code with those arguments against the real application.
    monkeypatch.setenv("OPERATOR_TOKEN", "operator-secret")
    monkeypatch.setenv("OPERATOR_ADMIN_TOKEN", "admin-secret")
    monkeypatch.setenv("KILL_SWITCH_FILE", str(tmp_path / "app-kill-switch.json"))
    application = journaled_app(tmp_path)
    application.state.kill_switch.tighten(KillSwitchState.PAUSED, reason="drill marker")

    async def send(request) -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://app") as client:
            return await client.request(
                request.get_method(),
                urlsplit(request.full_url).path,
                content=request.data,
                headers=dict(request.header_items()),
            )

    def urlopen(request, timeout):
        url = urlsplit(request.full_url)
        assert (url.hostname, url.port) == ("127.0.0.1", 8000)
        response = asyncio.run(send(request))
        assert response.status_code == 200, response.text
        return io.BytesIO(response.content)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(sys, "argv", ["-c", *args])
    exec(compile(drill_api_code(), "drill-api", "exec"), {"__name__": "__main__"})

    assert capsys.readouterr().out == "running\n"
    assert application.state.kill_switch.state is KillSwitchState.RUNNING
    rearm = application.state.kill_switch.audit_events[-1]
    assert rearm["actor"] == "admin"
    assert rearm["checklist"] == [key for key, _ in REARM_CHECKLIST]
    assert rearm["reason"].startswith("Restart drill 20")
    assert "every drill check passed" in rearm["reason"]


@needs_sh
def test_drill_fails_when_its_rearm_is_refused(tmp_path) -> None:
    env = drill_env(tmp_path, FAKE_REARM_REFUSED="1")
    assert run_script("drill.sh", env, "before-reboot").returncode == 0

    after = run_script("drill.sh", env, "after-reboot")

    assert after.returncode != 0
    assert "CHECK rearm: FAIL state=unavailable" in after.stdout
    assert "RESULT after-reboot: FAIL (1 failed checks)" in after.stdout
    assert (tmp_path / "kill-switch").read_text().strip() == "paused"


@needs_sh
def test_drill_fails_and_stays_paused_when_rows_change_across_reboot(tmp_path) -> None:
    env = drill_env(tmp_path)
    assert run_script("drill.sh", env, "before-reboot").returncode == 0
    counts = tmp_path / "counts.txt"
    counts.write_text(counts.read_text().replace("orders=2", "orders=1"), encoding="utf-8")

    after = run_script("drill.sh", env, "after-reboot")

    assert after.returncode != 0
    assert "CHECK reboot-rows: FAIL" in after.stdout
    assert "RESULT after-reboot: FAIL (1 failed checks)" in after.stdout
    assert "INFO kill switch left paused" in after.stdout
    assert not (tmp_path / "rearm-role").exists()


def write_counts(path: Path, **changes: str) -> Path:
    """Write the drill's counts file with some lines changed; a value of "" drops the line."""
    lines = []
    seen = set()
    for line in DRILL_COUNTS:
        name = line.split("=", 1)[0]
        seen.add(name)
        value = changes.get(name, line.split("=", 1)[1])
        if value != "":
            lines.append(f"{name}={value}")
    lines.extend(f"{name}={value}" for name, value in changes.items() if name not in seen)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


def drill_after_reboot(tmp_path: Path, baseline: dict[str, str], later: dict[str, str]):
    """Run before-reboot on the baseline counts, then after-reboot on the later ones."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    env = drill_env(tmp_path)
    write_counts(tmp_path / "counts.txt", **baseline)
    before = run_script("drill.sh", env, "before-reboot")
    assert before.returncode == 0, before.stdout + before.stderr
    write_counts(tmp_path / "counts.txt", **later)
    return run_script("drill.sh", env, "after-reboot")


def assert_paused_after_a_row_failure(tmp_path: Path, after, detail: str) -> None:
    assert after.returncode != 0, after.stdout
    assert f"CHECK reboot-rows: FAIL {detail}" in after.stdout, after.stdout
    assert "RESULT after-reboot: FAIL (1 failed checks)" in after.stdout
    assert "INFO kill switch left paused" in after.stdout
    assert not (tmp_path / "rearm-role").exists()
    assert (tmp_path / "kill-switch").read_text().strip() == "paused"


@needs_sh
def test_drill_passes_the_drift_a_live_app_makes_and_rearms(tmp_path) -> None:
    # The 2026-12-21 diff on the paper VPS: the app saved broker snapshots on its own schedule
    # and the watch feed pruned old candles at its first cycle after each start.
    env = drill_env(tmp_path)
    write_counts(
        tmp_path / "counts.txt",
        market_candles="8640",
        portfolio_snapshots="40",
        positions_snapshot="80",
        balances_snapshot="120",
        equity_curve="9",
        restart_events="30",
    )
    write_counts(
        tmp_path / "counts.2.txt",
        market_candles="8624",
        portfolio_snapshots="41",
        positions_snapshot="82",
        balances_snapshot="123",
        equity_curve="9",
        restart_events="31",
    )

    before = run_script("drill.sh", env, "before-reboot")

    assert before.returncode == 0, before.stdout + before.stderr
    assert "CHECK app-restart-rows: PASS row counts unchanged" in before.stdout
    assert "RESULT before-reboot: PASS" in before.stdout

    write_counts(
        tmp_path / "counts.3.txt",
        market_candles="8610",
        portfolio_snapshots="42",
        positions_snapshot="84",
        balances_snapshot="126",
        equity_curve="10",
        restart_events="32",
        heartbeat_events="2",
    )
    after = run_script("drill.sh", env, "after-reboot")

    assert after.returncode == 0, after.stdout + after.stderr
    assert "CHECK reboot-rows: PASS row counts unchanged" in after.stdout
    assert "CHECK rearm: PASS state=running" in after.stdout
    assert "INFO kill switch left running (was running before the drill)" in after.stdout
    assert "INFO   portfolio_snapshots=42" in after.stdout
    assert "INFO   heartbeat_events=2" in after.stdout
    assert (tmp_path / "rearm-role").read_text().strip() == "admin"


@needs_sh
def test_drill_names_what_changed_when_the_app_restart_changes_a_protected_count(tmp_path) -> None:
    env = drill_env(tmp_path)
    write_counts(tmp_path / "counts.2.txt", orders="3", portfolio_snapshots="9")

    before = run_script("drill.sh", env, "before-reboot")

    assert before.returncode != 0
    assert "CHECK app-restart-rows: FAIL orders 2->3" in before.stdout
    rows_line = next(line for line in before.stdout.splitlines() if "app-restart-rows" in line)
    assert "portfolio_snapshots" not in rows_line
    assert "RESULT before-reboot: FAIL (1 failed checks)" in before.stdout


@needs_sh
def test_drill_passes_the_rows_a_trading_cycle_records_while_paused_and_rearms(tmp_path) -> None:
    # The 2026-12-21 20:05 UTC drill: the baseline was taken before a five-minute candle closed,
    # the app came back from the reboot as it closed, and the cycle recorded one signal and one
    # (refused, because the kill switch was paused) risk decision for each of two coins.
    env = drill_env(tmp_path)
    write_counts(tmp_path / "counts.2.txt", signals="5", risk_decisions="5")

    before = run_script("drill.sh", env, "before-reboot")

    assert before.returncode == 0, before.stdout + before.stderr
    assert "CHECK app-restart-rows: PASS row counts unchanged" in before.stdout

    write_counts(tmp_path / "counts.3.txt", signals="7", risk_decisions="7")
    after = run_script("drill.sh", env, "after-reboot")

    assert after.returncode == 0, after.stdout + after.stderr
    assert "CHECK reboot-rows: PASS row counts unchanged" in after.stdout
    assert "CHECK rearm: PASS state=running" in after.stdout
    assert "INFO kill switch left running (was running before the drill)" in after.stdout
    assert "INFO   signals=7" in after.stdout
    assert "INFO   risk_decisions=7" in after.stdout
    assert (tmp_path / "rearm-role").read_text().strip() == "admin"


@needs_sh
def test_drill_still_fails_on_an_order_that_arrives_with_a_cycle_while_paused(tmp_path) -> None:
    # A cycle's signals and decisions are fine; an order or fill from the same window is not,
    # because a paused kill switch must stop every new order.
    after = drill_after_reboot(
        tmp_path,
        {},
        {"signals": "5", "risk_decisions": "5", "orders": "3", "fills": "5"},
    )

    assert_paused_after_a_row_failure(tmp_path, after, "fills 4->5;orders 2->3")
    rows_line = next(line for line in after.stdout.splitlines() if "reboot-rows" in line)
    assert rows_line.endswith("fills 4->5;orders 2->3"), rows_line


PROTECTED_COUNTS = {
    "orders": 2,
    "fills": 4,
    "discrepancies": 1,
    "audit_notes": 2,
    "system_events": 2,
}


@needs_sh
@pytest.mark.parametrize(
    ("name", "step"), [(name, step) for name in PROTECTED_COUNTS for step in (1, -1)]
)
def test_drill_fails_when_a_decision_or_audit_count_moves_either_way(tmp_path, name, step) -> None:
    baseline = {key: str(value) for key, value in PROTECTED_COUNTS.items()}
    moved = PROTECTED_COUNTS[name] + step

    after = drill_after_reboot(tmp_path, baseline, {**baseline, name: str(moved)})

    assert_paused_after_a_row_failure(tmp_path, after, f"{name} {PROTECTED_COUNTS[name]}->{moved}")


@needs_sh
@pytest.mark.parametrize(
    "name",
    [
        "signals",
        "risk_decisions",
        "portfolio_snapshots",
        "positions_snapshot",
        "balances_snapshot",
        "equity_curve",
        "restart_events",
        "heartbeat_events",
    ],
)
def test_drill_fails_when_a_table_that_may_only_grow_loses_rows(tmp_path, name) -> None:
    after = drill_after_reboot(tmp_path, {name: "5"}, {name: "4"})

    assert_paused_after_a_row_failure(tmp_path, after, f"{name} 5->4")


@needs_sh
@pytest.mark.parametrize(
    "name",
    [
        "signals",
        "risk_decisions",
        "portfolio_snapshots",
        "positions_snapshot",
        "balances_snapshot",
        "equity_curve",
        "restart_events",
        "heartbeat_events",
        "market_candles",
    ],
)
def test_drill_lets_a_table_the_app_writes_on_its_own_grow(tmp_path, name) -> None:
    after = drill_after_reboot(tmp_path, {name: "5"}, {name: "50"})

    assert after.returncode == 0, after.stdout
    assert "CHECK reboot-rows: PASS row counts unchanged" in after.stdout
    assert "CHECK rearm: PASS state=running" in after.stdout


@needs_sh
def test_drill_lets_heartbeats_land_while_waiting_for_the_owners_yes(tmp_path) -> None:
    # The heartbeat is saved once an hour after each start, so a long wait before the reboot
    # adds rows; any other new system event in the same window still fails.
    quiet = drill_after_reboot(tmp_path / "quiet", {}, {"heartbeat_events": "3"})
    assert quiet.returncode == 0, quiet.stdout
    assert "CHECK reboot-rows: PASS row counts unchanged" in quiet.stdout

    noisy = drill_after_reboot(
        tmp_path / "noisy", {}, {"heartbeat_events": "3", "system_events": "1"}
    )
    assert_paused_after_a_row_failure(tmp_path / "noisy", noisy, "system_events 0->1")


@needs_sh
def test_drill_lets_restarts_add_rows_but_not_other_system_events(tmp_path) -> None:
    env = drill_env(tmp_path)
    assert run_script("drill.sh", env, "before-reboot").returncode == 0
    # A restart records one `restart` system event; the drill must not count it as drift.
    write_counts(tmp_path / "counts.txt", restart_events="3")
    quiet = run_script("drill.sh", env, "after-reboot")
    assert "CHECK reboot-rows: PASS row counts unchanged" in quiet.stdout
    # Any other new system event still fails.
    write_counts(tmp_path / "counts.txt", restart_events="3", system_events="1")
    noisy = run_script("drill.sh", env, "after-reboot")
    assert "CHECK reboot-rows: FAIL system_events 0->1" in noisy.stdout


@needs_sh
def test_drill_fails_when_the_migration_version_changes(tmp_path) -> None:
    after = drill_after_reboot(tmp_path, {}, {"alembic_version": "0006_something_else"})

    assert_paused_after_a_row_failure(
        tmp_path, after, "alembic_version 0005_risk_decisions->0006_something_else"
    )


@needs_sh
def test_drill_lists_every_count_that_broke_its_rule(tmp_path) -> None:
    after = drill_after_reboot(
        tmp_path,
        {"portfolio_snapshots": "5"},
        {"orders": "1", "fills": "9", "portfolio_snapshots": "4", "market_candles": "500"},
    )

    assert_paused_after_a_row_failure(
        tmp_path, after, "fills 4->9;orders 2->1;portfolio_snapshots 5->4"
    )


@needs_sh
def test_drill_fails_when_the_candle_table_that_held_candles_is_emptied(tmp_path) -> None:
    after = drill_after_reboot(tmp_path, {"market_candles": "500"}, {"market_candles": "0"})

    assert_paused_after_a_row_failure(tmp_path, after, "market_candles 500->0")


@needs_sh
def test_drill_lets_the_candle_table_shrink_to_what_the_retention_keeps(tmp_path) -> None:
    after = drill_after_reboot(tmp_path, {"market_candles": "500"}, {"market_candles": "484"})

    assert after.returncode == 0, after.stdout
    assert "CHECK reboot-rows: PASS row counts unchanged" in after.stdout


@needs_sh
@pytest.mark.parametrize(
    ("later", "detail"),
    [
        ({"orders": ""}, "orders 2->missing"),
        ({"portfolio_snapshots": ""}, "portfolio_snapshots 1->missing"),
        ({"market_candles": ""}, "market_candles 0->missing"),
        ({"new_table": "1"}, "new_table missing->1"),
        ({"portfolio_snapshots": "many"}, "portfolio_snapshots 1->many"),
        ({"market_candles": "many"}, "market_candles 0->many"),
    ],
)
def test_drill_fails_closed_on_a_count_it_cannot_read_or_does_not_know(
    tmp_path, later, detail
) -> None:
    after = drill_after_reboot(tmp_path, {}, later)

    assert_paused_after_a_row_failure(tmp_path, after, detail)


@needs_sh
def test_drill_compares_a_count_it_does_not_know_exactly(tmp_path) -> None:
    same = drill_after_reboot(tmp_path / "same", {"new_table": "4"}, {"new_table": "4"})
    assert same.returncode == 0, same.stdout

    more = drill_after_reboot(tmp_path / "more", {"new_table": "4"}, {"new_table": "5"})
    assert_paused_after_a_row_failure(tmp_path / "more", more, "new_table 4->5")


@needs_sh
def test_drill_fails_when_the_later_counts_are_empty(tmp_path) -> None:
    env = drill_env(tmp_path)
    assert run_script("drill.sh", env, "before-reboot").returncode == 0
    (tmp_path / "counts.txt").write_text("", encoding="utf-8")

    after = run_script("drill.sh", env, "after-reboot")

    assert after.returncode != 0
    assert "CHECK reboot-rows: FAIL" in after.stdout
    assert "CHECK reboot-rows: FAIL counts unreadable" in after.stdout
    assert not (tmp_path / "rearm-role").exists()


def test_drill_counts_sql_keeps_restart_and_heartbeat_events_apart(tmp_path) -> None:
    script = (ROOT / "deploy" / "drill.sh").read_text()
    sql = script.split("<<'SQL'", 1)[1].split("\n", 1)[1].split("\nSQL\n", 1)[0]
    # Same names as `api.system_events`, so the drill and the app cannot drift apart.
    assert f"'{RESTART_EVENT}'" in sql and f"'{HEARTBEAT_EVENT}'" in sql

    database = sqlite3.connect(":memory:")
    for table in (
        "signals",
        "risk_decisions",
        "orders",
        "fills",
        "audit_notes",
        "market_candles",
        "portfolio_snapshots",
        "positions_snapshot",
        "balances_snapshot",
        "equity_curve",
        "discrepancies",
    ):
        database.execute(f"CREATE TABLE {table} (id INTEGER)")
    database.execute("CREATE TABLE alembic_version (version_num TEXT)")
    database.execute("INSERT INTO alembic_version VALUES ('0099_head')")
    database.execute("CREATE TABLE system_events (event_type TEXT)")
    events = [RESTART_EVENT] * 3 + [HEARTBEAT_EVENT] * 5
    events += [DISCONNECT_EVENT, GAP_FILL_EVENT, "kill_switch_transition"]
    database.executemany("INSERT INTO system_events VALUES (?)", [(event,) for event in events])
    database.execute("INSERT INTO orders VALUES (1)")

    lines = [row[0] for row in database.execute(sql.rstrip(";"))]
    counted = dict(line.split("=", 1) for line in lines)

    assert len(lines) == len(counted)
    assert counted["system_events"] == "3"
    assert counted["restart_events"] == "3"
    assert counted["heartbeat_events"] == "5"
    assert counted["orders"] == "1"
    assert counted["alembic_version"] == "0099_head"
    assert set(counted) == {
        "alembic_version",
        "signals",
        "risk_decisions",
        "orders",
        "fills",
        "system_events",
        "restart_events",
        "heartbeat_events",
        "audit_notes",
        "market_candles",
        "portfolio_snapshots",
        "positions_snapshot",
        "balances_snapshot",
        "equity_curve",
        "discrepancies",
    }


@needs_sh
def test_drill_leaves_a_halt_halted_and_checks_it_across_restarts(tmp_path) -> None:
    env = drill_env(tmp_path)
    (tmp_path / "kill-switch").write_text("halted\n", encoding="utf-8")

    before = run_script("drill.sh", env, "before-reboot")
    after = run_script("drill.sh", env, "after-reboot")

    assert before.returncode == 0, before.stdout + before.stderr
    assert "CHECK app-restart-kill-switch: PASS state=halted" in before.stdout
    assert after.returncode == 0, after.stdout + after.stderr
    assert "CHECK reboot-kill-switch: PASS state=halted" in after.stdout
    assert "INFO kill switch left halted (was halted before the drill)" in after.stdout
    assert (tmp_path / "kill-switch").read_text().strip() == "halted"
    assert not (tmp_path / "rearm-role").exists()


@needs_sh
def test_drill_fails_when_the_marker_does_not_survive_a_restart(tmp_path) -> None:
    env = drill_env(tmp_path)
    assert run_script("drill.sh", env, "before-reboot").returncode == 0
    (tmp_path / "kill-switch").write_text("running\n", encoding="utf-8")

    after = run_script("drill.sh", env, "after-reboot")

    assert after.returncode != 0
    assert "CHECK reboot-kill-switch: FAIL state=running" in after.stdout
    assert not (tmp_path / "rearm-role").exists()


@needs_sh
def test_drill_fails_when_startup_recovery_halted(tmp_path) -> None:
    env = drill_env(tmp_path, FAKE_RECOVERY="halted")

    result = run_script("drill.sh", env, "before-reboot")

    assert result.returncode != 0
    assert "CHECK app-restart-recovery: FAIL status=halted" in result.stdout


@needs_sh
def test_drill_fails_when_startup_recovery_is_unavailable(tmp_path) -> None:
    env = drill_env(tmp_path, FAKE_RECOVERY="unavailable")

    result = run_script("drill.sh", env, "before-reboot")

    assert result.returncode != 0
    assert "CHECK app-restart-recovery: FAIL status=unavailable" in result.stdout


@needs_sh
@pytest.mark.parametrize(("mode", "scope"), [("live", "none"), ("paper", "trade")])
def test_drill_refuses_live_or_trade_capable_configuration(tmp_path, mode, scope) -> None:
    env = drill_env(tmp_path, mode=mode, scope=scope)

    result = run_script("drill.sh", env, "before-reboot")

    assert result.returncode == 2
    assert "refusing" in result.stderr
    assert not (tmp_path / "calls.log").exists()


def test_restore_drill_workflow_is_manual_or_scheduled_and_keeps_secrets_out_of_logs() -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "restore-drill.yml").read_text())
    triggers = workflow[True]
    job = workflow["jobs"]["restore"]
    script = "\n".join(step.get("run", "") for step in job["steps"])

    assert set(triggers) == {"schedule", "workflow_dispatch", "pull_request"}
    assert triggers["pull_request"] == {"types": ["labeled"]}
    assert "github.event.pull_request.head.repo.full_name == github.repository" in job["if"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "sh deploy/restore-verify-postgres.sh" in script
    assert "set -x" not in script
    assert "${{ secrets." not in script
    assert job["steps"][-1]["if"] == "always()"


def test_vps_bootstrap_generates_paper_only_env_without_printing_secrets() -> None:
    script = (ROOT / "deploy" / "bootstrap-vps.sh").read_text()
    printed = "\n".join(line for line in script.splitlines() if "printf" in line or "echo" in line)

    assert "TRADING_MODE=paper" in script
    assert "CREDENTIAL_SCOPE=none" in script
    assert 'if [ ! -f "$env_file" ]; then' in script
    assert 'chmod 0600 "$env_file"' in script
    assert "set -x" not in script
    for secret in ("db_password", "OPERATOR_TOKEN", "OPERATOR_ADMIN_TOKEN", "openssl rand"):
        assert secret not in printed


@needs_sh
def test_drill_status_reports_kill_switch_and_recovery(tmp_path) -> None:
    env = drill_env(tmp_path, FAKE_RECOVERY="halted")

    result = run_script("drill.sh", env, "status")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["kill_switch=running", "recovery=halted"]


DIAGNOSTICS = "\n".join(
    [
        "diagnose mode=paper credential_scope=none at=2026-10-06T14:30:00+00:00",
        "kill_switch=halted",
        "recovery=reconciled",
        "pending_orders=0",
    ]
)


@needs_sh
def test_drill_diagnose_prints_the_apps_report_and_changes_nothing(tmp_path) -> None:
    env = drill_env(tmp_path, FAKE_DIAGNOSTICS=DIAGNOSTICS)

    result = run_script("drill.sh", env, "diagnose")

    assert result.returncode == 0, result.stderr
    assert result.stdout == DIAGNOSTICS + "\n"
    assert (tmp_path / "diagnose-path").read_text().strip() == "/operator/diagnostics?limit=5"
    calls = (tmp_path / "calls.log").read_text()
    # One read-only request to the app and nothing else: no database, restart, or re-arm call,
    # no write verb, and not even the drill's own state directory.
    assert calls.count("docker compose") == 1
    assert "GET /operator/diagnostics?limit=5 operator report" in calls
    for forbidden in ("exec -T db", " restart", "up -d", "POST /operator", "psql", "rearm"):
        assert forbidden not in calls
    assert not (tmp_path / "state").exists()
    assert "never-printed" not in result.stdout + result.stderr + calls


@needs_sh
def test_drill_diagnose_passes_the_requested_count_to_the_app(tmp_path) -> None:
    env = drill_env(tmp_path, FAKE_DIAGNOSTICS=DIAGNOSTICS)

    result = run_script("drill.sh", env, "diagnose", "12")

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "diagnose-path").read_text().strip() == "/operator/diagnostics?limit=12"


@needs_sh
@pytest.mark.parametrize("count", ["abc", "-1", "1.5", "5;ls"])
def test_drill_diagnose_refuses_a_count_that_is_not_a_whole_number(tmp_path, count) -> None:
    env = drill_env(tmp_path, FAKE_DIAGNOSTICS=DIAGNOSTICS)

    result = run_script("drill.sh", env, "diagnose", count)

    assert result.returncode == 2
    assert "usage: drill.sh diagnose" in result.stderr
    assert not (tmp_path / "calls.log").exists()


@needs_sh
@pytest.mark.parametrize(
    ("mode", "scope"), [("live", "none"), ("paper", "trade"), ("live", "trade")]
)
def test_drill_diagnose_refuses_live_or_trade_capable_configuration(tmp_path, mode, scope) -> None:
    env = drill_env(tmp_path, mode=mode, scope=scope, FAKE_DIAGNOSTICS=DIAGNOSTICS)

    result = run_script("drill.sh", env, "diagnose")

    assert result.returncode == 2
    assert "refusing" in result.stderr
    assert result.stdout == ""
    assert not (tmp_path / "calls.log").exists()  # the app was never asked
    assert not (tmp_path / "state").exists()


@needs_sh
def test_drill_diagnose_fails_plainly_when_the_app_does_not_answer(tmp_path) -> None:
    env = drill_env(tmp_path, FAKE_DIAGNOSTICS=DIAGNOSTICS, FAKE_DIAGNOSE_DOWN="1")

    result = run_script("drill.sh", env, "diagnose")

    assert result.returncode == 1
    assert result.stdout == ""
    assert "the app did not return its report" in result.stderr


def test_drill_api_helper_prints_the_diagnostic_report_as_plain_lines(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("OPERATOR_TOKEN", "operator-secret")
    monkeypatch.setenv("OPERATOR_ADMIN_TOKEN", "admin-secret")
    monkeypatch.setenv("KILL_SWITCH_FILE", str(tmp_path / "app-kill-switch.json"))
    application, _ = diagnostics_app(tmp_path, RoundingVenue())

    async def send(request) -> httpx.Response:
        url = urlsplit(request.full_url)
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://app") as client:
            return await client.request(
                request.get_method(),
                f"{url.path}?{url.query}",
                headers=dict(request.header_items()),
            )

    def urlopen(request, timeout):
        response = asyncio.run(send(request))
        assert response.status_code == 200, response.text
        return io.BytesIO(response.content)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(
        sys, "argv", ["-c", "GET", "/operator/diagnostics?limit=5", "operator", "report"]
    )
    exec(compile(drill_api_code(), "drill-api", "exec"), {"__name__": "__main__"})

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("diagnose mode=paper credential_scope=view at=")
    assert lines[1:4] == ["kill_switch=running", "recovery=not_run", lines[3]]
    assert "pending_orders=0" in lines
    assert not any(line.startswith(("[", '"')) for line in lines)  # not a JSON dump
    assert "operator-secret" not in "\n".join(lines)


def test_drill_backup_phase_fails_on_any_error_in_the_run_log() -> None:
    script = (ROOT / "deploy" / "drill.sh").read_text()

    assert "grep -cE 'ERROR|Forbidden|AccessDenied'" in script
    assert "check backup-log-clean" in script


def test_restart_rehearsal_is_manual_uses_no_secrets_and_proves_fail_closed_restart() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "restart-rehearsal.yml").read_text()
    )
    job = workflow["jobs"]["rehearsal"]
    script = "\n".join(step.get("run", "") for step in job["steps"])

    assert set(workflow[True]) == {"workflow_dispatch", "pull_request"}
    assert workflow[True]["pull_request"] == {"types": ["labeled"]}
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets." not in (ROOT / ".github" / "workflows" / "restart-rehearsal.yml").read_text()
    assert "TRADING_MODE=paper" in script
    assert "sudo systemctl restart docker" in script
    assert "'pending_submit'" in script
    assert "grep -qx 'kill_switch=halted'" in script
    assert "system_events=1" in script
    assert "INFO kill switch left running (was running before the drill)" in script
    assert "grep -qx 'restore_verified=1'" in script
    assert job["steps"][-1]["if"] == "always()"


LEGACY_MANIFEST = [
    line
    for line in MANIFEST
    if line.split("=")[0] not in {"system_events", "audit_notes", "market_candles"}
]


@needs_sh
def test_restore_verifies_older_backups_against_their_own_table_list(tmp_path) -> None:
    result = restore(tmp_path, LEGACY_MANIFEST, LEGACY_MANIFEST)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "restore_verified=1"
    psql_call = next(
        line
        for line in (tmp_path / "restore" / "calls.log").read_text().splitlines()
        if line.startswith("psql") and "ON_ERROR_STOP" in line
    )
    assert "FROM orders" in psql_call
    assert "market_candles" not in psql_call


@needs_sh
@pytest.mark.parametrize(
    ("manifest", "error"),
    [
        (
            [line for line in MANIFEST if not line.startswith("orders=")],
            "lacks required table orders",
        ),
        ([line for line in MANIFEST if not line.startswith("alembic")], "lacks alembic_version"),
        ([*MANIFEST, "orders;drop table fills=1"], "malformed"),
    ],
    ids=["missing-required-table", "missing-migration", "unsafe-table-name"],
)
def test_restore_refuses_incomplete_or_malformed_manifests(tmp_path, manifest, error) -> None:
    result = restore(tmp_path, manifest, manifest)

    assert result.returncode != 0
    assert error in result.stderr
    assert "restore_verified" not in result.stdout
    assert "pg_restore" not in (tmp_path / "restore" / "calls.log").read_text()


def migration_head() -> str:
    revisions, parents = set(), set()
    for path in (ROOT / "alembic" / "versions").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        revisions.update(re.findall(r'^revision = "(.*)"$', text, re.MULTILINE))
        parents.update(re.findall(r'^down_revision = "(.*)"$', text, re.MULTILINE))
    (head,) = revisions - parents
    return head


@needs_sh
def test_drill_expects_the_checkout_migration_head_not_a_fixed_revision() -> None:
    script = (ROOT / "deploy" / "drill.sh").read_text(encoding="utf-8")
    assert not re.search(r"\b\d{4}_[a-z_]+", script), "the drill must not pin a revision"
    body = script.split("alembic_head() {", 1)[1].split("\n}\n", 1)[0]
    assert SH is not None
    program = f'project_dir="$1"\nalembic_head() {{{body}\n}}\nalembic_head'
    result = subprocess.run(
        [SH, "-c", program, "sh", str(ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [migration_head()] == ["0012_operator_settings"]

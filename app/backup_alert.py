"""Tell the operator that the nightly backup failed, through the app's own alert sinks.

``deploy/backup-postgres.sh`` runs ``python -m app.backup_alert <reason>`` inside the app
container when a backup run has finally failed. The container already holds the alert
settings (ntfy topic, SMTP), so the host script and ``/etc/crypto-trader/backup.env`` never
read, copy or log them. This is a separate short-lived process: it sends to the phone and
email destinations but does not add a row to the running app's dashboard alert list.

The reason is one of a fixed set and the command writes the message itself, so no free text
and no setting value can travel from the script into an alert. Exit status: 0 when at least
one destination was sent, 2 for invalid alert settings, 3 when no destination is configured,
4 when every destination failed. Nothing printed names a topic, token, address or host.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Mapping, Sequence

from api.alerts import Alert, AlertConfigurationError, AlertRouter, build_alert_router

CONDITION = "backup_failed"
# An ordinary push, not the urgent one a halt uses: earlier backups are untouched and the
# next scheduled run tries again.
SEVERITY = "warning"
MAX_ATTEMPTS = 99

_REASSURANCE = (
    "Trading is not affected and earlier backups are untouched. "
    "Ask your agent to check the backup log."
)

# Plain-language text for each reason the backup script can give. ``{attempts}`` is the only
# placeholder, and only ``rows_changed`` uses it.
REASONS: dict[str, str] = {
    "rows_changed": (
        "The nightly database backup was not kept. The data kept changing while it was "
        "being copied, on all {attempts} tries, so no copy could be trusted. "
    ),
    "dump_failed": "The nightly database backup failed: the database could not be copied. ",
    "encrypt_failed": (
        "The nightly database backup failed: the copy could not be encrypted, so nothing "
        "was stored. "
    ),
    "upload_failed": (
        "The nightly database backup was made but could not be copied off the server, so "
        "nothing new was stored off-site. "
    ),
    "settings": (
        "The nightly database backup did not start: a backup setting is missing or not valid. "
    ),
    "failed": "The nightly database backup failed. ",
}


def build_alert(reason: str, attempts: int = 1) -> Alert:
    """The alert for one backup failure; ``reason`` must be a key of ``REASONS``."""

    return Alert(
        condition=CONDITION,
        severity=SEVERITY,
        message=REASONS[reason].format(attempts=attempts) + _REASSURANCE,
    )


def _attempts(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("attempts must be a whole number") from exc
    if not 1 <= value <= MAX_ATTEMPTS:
        raise argparse.ArgumentTypeError(f"attempts must be from 1 to {MAX_ATTEMPTS}")
    return value


async def _deliver(router: AlertRouter, alert: Alert) -> int:
    try:
        if not router.configured_destinations:
            print("backup alert not sent: no alert destination is configured", file=sys.stderr)
            return 3
        deliveries = await router.route(alert)
    finally:
        await router.close()
    sent = [delivery.destination for delivery in deliveries if delivery.status == "sent"]
    failed = [delivery.destination for delivery in deliveries if delivery.status != "sent"]
    if failed:
        print(f"backup alert failed for: {', '.join(failed)}", file=sys.stderr)
    if not sent:
        print("backup alert not sent: every destination failed", file=sys.stderr)
        return 4
    print(f"backup alert sent to: {', '.join(sent)}")
    return 0


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    router: AlertRouter | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.backup_alert",
        description="Send one 'nightly backup failed' alert to the configured destinations.",
    )
    parser.add_argument("reason", choices=sorted(REASONS))
    parser.add_argument(
        "--attempts",
        type=_attempts,
        default=1,
        help="how many tries the backup made (used in the 'rows_changed' text)",
    )
    args = parser.parse_args(argv)
    settings = os.environ if environ is None else environ
    try:
        active = router if router is not None else build_alert_router(settings)
    except AlertConfigurationError as exc:
        # The error names the setting, never its value.
        print(f"backup alert not sent: invalid alert settings ({exc})", file=sys.stderr)
        return 2
    return asyncio.run(_deliver(active, build_alert(args.reason, args.attempts)))


if __name__ == "__main__":
    raise SystemExit(main())

# Phase 1.8 deployment, backups, and restore

This runbook deploys the service with Docker Compose, keeps the PostgreSQL and
kill-switch state on named volumes, and makes database backups useful only when
the encrypted artifact has been restored into a separate scratch database.

## Safety boundary

- Use a dedicated VPS and a static egress IP. Add that IP to an exchange allowlist
  only for the credential scope approved for the selected mode.
- Keep `TRADING_MODE=paper` and `CREDENTIAL_SCOPE=none` until the separate live
  activation card is accepted. This card does not authorize live trading.
- Store the production `.env` and the backup environment file outside Git with
  mode `0600`. The repository contains no credentials or database dumps.
- Do not use `docker compose down -v`; named volumes contain the recovery state.
- The app container runs `alembic upgrade head` before the application process and
  exits if the database URL is absent or the migration fails.

## VPS deployment

Install Docker Compose, `age`, `rclone`, and the operator-approved rclone remote
on the VPS. Clone the exact reviewed commit into
`/opt/algorithmic-crypto-trader`, then create `/opt/algorithmic-crypto-trader/.env`
with the values below. Generate every `REPLACE_*` value locally; do not paste
credentials into a shell history, issue, or log.

```text
POSTGRES_DB=trader
POSTGRES_USER=trader
POSTGRES_PASSWORD=REPLACE_WITH_RANDOM_DATABASE_PASSWORD
DATABASE_URL=postgresql+psycopg://trader:REPLACE_WITH_URL_ESCAPED_PASSWORD@db:5432/trader
TRADING_MODE=paper
CREDENTIAL_SCOPE=none
BROKER_PROVIDER=
OPERATOR_TOKEN=REPLACE_WITH_RANDOM_OPERATOR_TOKEN
OPERATOR_ADMIN_TOKEN=REPLACE_WITH_RANDOM_ADMIN_TOKEN
PAPER_RUNTIME_ENABLED=0
```

Leave the runtime disabled while `BROKER_PROVIDER` is empty. For the approved
Gemini Sandbox paper deployment, configure the Sandbox broker, change
`PAPER_RUNTIME_ENABLED=1`, and select at least one alert path in the same
protected `.env`. The full non-secret defaults and ntfy/SMTP contracts are in
[Paper runtime and operator alerts](phase-1.9-paper-runtime-alerts.md). Alert
tokens, SMTP passwords, topic URLs, and recipient addresses are secrets or
private operator data and must not be copied into deployment output.

Start and check the deployment:

```sh
cd /opt/algorithmic-crypto-trader
docker compose -f docker-compose.yml -f deploy/docker-compose.vps.yml --env-file .env up -d --build
docker compose -f docker-compose.yml -f deploy/docker-compose.vps.yml ps
curl --fail http://127.0.0.1:8000/health
```

The expected recovery properties are: the PostgreSQL container keeps its named
volume, the app waits for PostgreSQL health, migrations run before startup, and
the kill-switch file remains on `kill-switch-data`.

## Startup recovery

Before the HTTP server starts, `app.main` runs startup recovery against the
persisted database state:

1. Orders persisted as `pending_submit` or `unknown` are queried at the broker by
   their persisted `client_order_id` and never resubmitted. Broker state and
   fills are written back to PostgreSQL.
2. Non-terminal orders, their persisted fills, and the latest persisted
   broker-sourced portfolio snapshot (`portfolio_snapshots` batch) are
   reconciled against the broker. The broker result is saved as the new
   snapshot.
3. Any unreadable database, unavailable broker, order the broker has no record
   of, missing portfolio baseline, or divergence trips the kill switch to
   `HALTED`. Only an administrator re-arm, after the re-arm review, lowers it.
   The halt is saved as a kill-switch transition in `system_events`.

The result is shown as "Startup recovery" on the operator dashboard and under
`recovery` in `/operator/state`. It runs in the server's startup phase, on the
same event loop that later serves requests, so a provider adapter stays usable
after recovery. uvicorn accepts connections only after it completes.

`BROKER_PROVIDER` selects the venue that actually holds this mode's orders:

- empty: no provider. This is valid for backtest, replay, and the credential-free
  paper drill. A clean database reports `no_broker`, and any pending order halts
  trading because it cannot be resolved.
- `gemini-sandbox`: `paper` only, with `GEMINI_API_KEY` and `GEMINI_API_SECRET`.
- `coinbase`: `live` only, with `COINBASE_API_KEY` and `COINBASE_PRIVATE_KEY`.
  Paper orders against live Coinbase prices go to the in-memory simulator.
  Reconciling them against a real Coinbase account would halt every start and
  replace the paper baseline, so the service refuses that combination.

A missing credential or a mode mismatch stops the service before it accepts
requests. Fills are stored under the local order they belong to, even though
provider adapters label them with the venue's own order ID.

Migration `0004` backfills one baseline from pre-batch snapshot rows. A position
closed after its last legacy snapshot is carried into that baseline, so the
first recovery after the upgrade may halt on a divergence. Reconciliation then
saves the broker's state, and the next start reconciles after an operator
re-arms.

## Nightly encrypted off-box backup

The backup runs on the host and executes `pg_dump` and `psql` inside the `db`
container using that container's own `POSTGRES_USER` and `POSTGRES_DB`. The host
needs Docker Compose, `age`, and `rclone`; it does not need a database URL,
PostgreSQL client tools, or a published database port.

Create `/etc/crypto-trader/backup.env` with mode `0600`. It must define
`BACKUP_REMOTE` and `AGE_RECIPIENT`, and may set `COMPOSE_PROJECT_DIR` (default
`/opt/algorithmic-crypto-trader`) and `BACKUP_DIR` (default
`/var/backups/trader`). The unit runs with `ProtectHome=true`, so rclone reads
`/etc/crypto-trader/rclone.conf` (mode `0600`, never committed) and caches under
`/var/cache/crypto-trader-backup`. `/etc` is read-only to the unit, so use a
key-based remote (for example S3 or B2 keys) rather than an OAuth remote that
must rewrite its token. For the AWS S3 setup, including the least-privilege
policy and `RCLONE_S3_NO_HEAD=true` for versioned buckets, see the
[VPS drill](phase-1.8-vps-drill-checklist.md#one-time-setup).

```sh
install -d -m 0700 /etc/crypto-trader /var/backups/trader
install -m 0600 /root/.config/rclone/rclone.conf /etc/crypto-trader/rclone.conf
install -m 0644 deploy/systemd/crypto-trader-backup.service /etc/systemd/system/
install -m 0644 deploy/systemd/crypto-trader-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now crypto-trader-backup.timer
systemctl start crypto-trader-backup.service
journalctl -u crypto-trader-backup.service -n 20 --no-pager
systemctl status crypto-trader-backup.timer --no-pager
```

Each run writes two artifacts: `trader-<UTC>.dump.age`, an encrypted PostgreSQL
custom-format dump, and `trader-<UTC>.manifest.age`, an encrypted list of the
migration version and the row count of every durable state table. Row counts
are taken before and after the dump. If they differ, that dump is thrown away
and never encrypted or uploaded (see the next section). Temporary plaintext is
deleted in an exit trap, and only the two `.age` files are copied off-box. The
output contains only the two filenames.

### Retries and the failure alert

The app writes to the same tables while the backup runs: the five-minute candle
close and trading cycle, and a reconciliation pass about every five minutes
whose moment drifts, so it is not tied to the clock. A write inside the few
seconds a dump takes makes the before and after counts differ. This discarded
three nightly runs (2026-11-01, 2026-12-04 and 2026-12-20 UTC) before the script
retried (issue #216).

- **Quiet moment.** Every attempt, including the first, starts only between 60
  and 210 seconds past a five-minute mark, which keeps it away from the candle
  close and trading cycle. A run waits at most 150 seconds for that.
- **Retry.** A discarded attempt is retried after 90 seconds, up to 3 attempts in
  all. Each attempt takes a fresh pair of counts and a fresh dump; only an attempt
  whose counts match is encrypted and uploaded, so an inconsistent backup is
  never kept. After the last attempt the run exits 1, with nothing kept,
  uploaded or left as plaintext. The retry's different moment is what covers the
  reconciliation writes, which no clock window can dodge. The worst case is about
  12 minutes.
- **Settings.** These optional values go in `/etc/crypto-trader/backup.env`. Each
  is checked against the bounds below, and a value outside them fails the run
  with exit status 2 before any dump is taken.

  | Setting | Default | Allowed | Meaning |
  | --- | --- | --- | --- |
  | `BACKUP_MAX_ATTEMPTS` | `3` | 1 to 5 | Attempts in all. |
  | `BACKUP_RETRY_DELAY_SECONDS` | `90` | 10 to 600 | Pause after a discarded attempt. |
  | `BACKUP_QUIET_START_SECONDS` | `60` | 0 to 299 | Earliest start, in seconds past a five-minute mark. |
  | `BACKUP_QUIET_END_SECONDS` | `210` | 1 to 300 | Start before this many seconds past a mark. It must be above the start. |

  `BACKUP_QUIET_START_SECONDS=0` with `BACKUP_QUIET_END_SECONDS=300` turns the
  wait off. The Restart rehearsal workflow does this, because its disposable
  stack places no trades.
- **Alert.** When a run finally fails, for any reason (changed counts after the
  last attempt, the copy, encryption, the upload, or a missing or invalid
  setting), the script runs `python -m app.backup_alert <reason>` inside the app
  container through `docker compose exec`. That sends one `backup_failed`
  warning to the phone push and email destinations the app already uses (see
  [Paper runtime and operator alerts](phase-1.9-paper-runtime-alerts.md)). The
  container already holds the alert settings, so the host script, its unit and
  `backup.env` never read or log a topic, token or address. A successful run, or
  one that succeeds on a retry, sends nothing.
- **What the alert does not do.** It is sent by a separate short-lived process, so
  it does not appear in the dashboard's alert list. It cannot be sent while the
  app container is down; the unit then still shows `failed` in `systemctl status
  crypto-trader-backup.service` and the journal says `backup failure alert could
  not be delivered`. An alert that cannot be sent never changes the run's exit
  status. Only changed counts are retried: a failed copy, encryption or upload
  is reported but not repeated until the next night.

The new script and the alert command ship together: `app/backup_alert.py` is in
the app image, so deploy with `sh deploy/drill.sh deploy <commit>`, which
rebuilds it, before relying on the alert. Local tests stub `docker`, `age`,
`rclone`, `date` and `sleep` and show the retry, the give-up and the unchanged
success path; they are not evidence of a real alert reaching a phone, which
needs a deliberately failing run on the server.

## Scratch restore verification

On an isolated operator machine, install `age`, and either the PostgreSQL client
tools of the same major version as the scratch database (16 for the production
image) or Docker on Linux. Create a separate, empty scratch database and keep
the `age` identity file there. Never point this command at the production
database.

The restore and the row counts must use a client of the scratch database's own
major version. A newer one is not enough: a PostgreSQL 18 `pg_restore` sends
`SET transaction_timeout`, which a 16 database rejects, and `--exit-on-error`
stops there. The script reads the database's version first. When the local
`pg_restore` is a different major version, or missing, it runs both steps from
the `postgres:<major>-alpine` image instead, over the host network, with the
database URL in the container's environment rather than on its command line. If
it can neither match the version locally nor run Docker, it exits non-zero and
says so before restoring anything.

```sh
export AGE_IDENTITY_FILE=/secure/operator/trader-backup-identity.txt
export SCRATCH_DATABASE_URL=postgresql://restore_user:REPLACE_WITH_PASSWORD@127.0.0.1:5433/trader_restore
rclone copyto remote:trader/trader-20260923T021700Z.dump.age /secure/operator/trader-20260923T021700Z.dump.age
rclone copyto remote:trader/trader-20260923T021700Z.manifest.age /secure/operator/trader-20260923T021700Z.manifest.age
sh deploy/restore-verify-postgres.sh   /secure/operator/trader-20260923T021700Z.dump.age   /secure/operator/trader-20260923T021700Z.manifest.age
```

The script restores the dump and then compares the migration version and the
row count of every table named in the backup's own manifest. Older backups made
with a shorter table list therefore stay verifiable. The manifest must still
cover the core state tables, and malformed entries are rejected. It succeeds only when it prints
`verified <table>=<rows>` lines followed by `restore_verified=1`. Any
difference prints the mismatched lines and exits non-zero. Record the date,
reviewed commit, artifact names, scratch database identifier, the `verified`
lines, and operator initials in the private operations log. Do not commit that
log or the backup artifacts.

## Restart drill and incident response

1. Confirm the kill-switch state and record the current operator-approved mode.
2. Run `docker compose -f docker-compose.yml -f deploy/docker-compose.vps.yml restart app`.
   Then check `/health`, the operator dashboard's "Startup recovery" line, the
   persisted kill-switch state, and `docker compose ... logs app` for the
   `startup recovery` line, before allowing new entries.
3. For a host restart, use `systemctl reboot` only during the approved window.
   After reconnecting, check Docker, both named volumes, the app health
   endpoint, the startup recovery result, and the latest backup timer result.
4. If startup recovery reports `halted`, leave the kill switch halted, review
   the recorded discrepancies, capture redacted logs, and follow the incident
   owner process. Run `sh deploy/drill.sh diagnose` for the read-only report on
   pending orders, discrepancy values, and the projected-versus-broker balance
   (see the [VPS drill checklist](phase-1.8-vps-drill-checklist.md#diagnosing-a-halt)).
   Never retry an ambiguous order without querying the broker by its persisted
   client order ID.

## Evidence boundary

Local tests exercise startup recovery against SQLite and run the backup and
restore scripts against stubbed `docker`, `age`, `rclone`, `psql`, and
`pg_restore` binaries. None of that is operational evidence. A Compose run,
VPS restart drill, and scratch restore are owner-run checks and must be
recorded separately from CI; follow the
[VPS drill checklist](phase-1.8-vps-drill-checklist.md). No provider write or live-trading activation is
part of this card.

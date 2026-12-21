#!/bin/sh

# Creates an encrypted custom-format dump plus an encrypted row-count manifest and
# copies only the encrypted artifacts to the configured off-box rclone destination.
# pg_dump and psql run inside the Compose `db` container with the container's own
# credentials, so the host never needs a database URL, network access to the
# database, or matching PostgreSQL client tools. No secret-bearing value is logged.
#
# The app writes to the same tables while this runs, so a dump whose before and after
# row counts differ is discarded, never kept. Each attempt starts away from the
# five-minute marks, when the app's candle close and trading cycle write, and a discarded
# attempt is retried a bounded number of times. When the run finally fails, for any
# reason, it asks the app container to send one alert through the app's own alert
# destinations (`python -m app.backup_alert`), so the host never reads an alert setting.
#
# Optional settings in backup.env (each checked against fixed bounds):
#   BACKUP_MAX_ATTEMPTS=3            attempts in all, 1 to 5
#   BACKUP_RETRY_DELAY_SECONDS=90    pause after a discarded attempt, 10 to 600
#   BACKUP_QUIET_START_SECONDS=60    an attempt starts no earlier than this many seconds
#   BACKUP_QUIET_END_SECONDS=210     ...and before this many seconds past a five-minute mark
#                                    (0 and 300 turn the wait off)
set -eu
umask 077

project_dir=${COMPOSE_PROJECT_DIR:-/opt/algorithmic-crypto-trader}
backup_dir=${BACKUP_DIR:-/var/backups/trader}
max_attempts=${BACKUP_MAX_ATTEMPTS:-3}
retry_delay=${BACKUP_RETRY_DELAY_SECONDS:-90}
quiet_start=${BACKUP_QUIET_START_SECONDS:-60}
quiet_end=${BACKUP_QUIET_END_SECONDS:-210}
bucket_seconds=300
timestamp=$(date -u +%Y%m%dT%H%M%SZ)
name="trader-${timestamp}.dump.age"
manifest_name="trader-${timestamp}.manifest.age"
encrypted_path="${backup_dir}/${name}"
encrypted_manifest="${backup_dir}/${manifest_name}"
plain_path="${backup_dir}/.${name}.plain"
manifest_before="${backup_dir}/.${manifest_name}.before"
manifest_after="${backup_dir}/.${manifest_name}.after"

# Must include every required_tables entry in restore-verify-postgres.sh.
tables='signals risk_decisions orders fills system_events audit_notes market_candles portfolio_snapshots positions_snapshot balances_snapshot equity_curve discrepancies'

# The step the run was in, and the attempt it was on, so a failure alert can say which.
stage=settings
attempt=1

cleanup() {
  rm -f -- "$plain_path" "$manifest_before" "$manifest_after"
}

compose() {
  docker compose --project-directory "$project_dir" \
    -f "$project_dir/docker-compose.yml" \
    -f "$project_dir/deploy/docker-compose.vps.yml" \
    --env-file "$project_dir/.env" "$@"
}

# Runs in the app container, which already holds the alert settings. A failure to send is
# reported but never changes the run's own exit status.
notify_failure() {
  case $stage in
    changing) reason=rows_changed ;;
    snapshot) reason=dump_failed ;;
    encrypt) reason=encrypt_failed ;;
    upload) reason=upload_failed ;;
    settings) reason=settings ;;
    *) reason=failed ;;
  esac
  if compose exec -T app python -m app.backup_alert "$reason" --attempts "$attempt" >&2; then
    echo "backup failure alert sent" >&2
  else
    echo "backup failure alert could not be delivered" >&2
  fi
}

finish() {
  status=$?
  trap - EXIT HUP INT TERM
  cleanup
  if [ "$status" -ne 0 ]; then
    notify_failure
  fi
  exit "$status"
}

trap finish EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# bounded NAME VALUE MIN MAX exits 2 unless VALUE is a whole number from MIN to MAX.
bounded() {
  case $2 in
    '' | *[!0-9]* | ??????*)
      echo "$1 must be a whole number from $3 to $4" >&2
      exit 2
      ;;
  esac
  if [ "$2" -lt "$3" ] || [ "$2" -gt "$4" ]; then
    echo "$1 must be a whole number from $3 to $4" >&2
    exit 2
  fi
}

# Starts an attempt only between quiet_start and quiet_end seconds past a five-minute mark.
wait_for_quiet_moment() {
  offset=$(($(date -u +%s) % bucket_seconds))
  if [ "$offset" -lt "$quiet_start" ]; then
    pause=$((quiet_start - offset))
  elif [ "$offset" -ge "$quiet_end" ]; then
    pause=$((bucket_seconds - offset + quiet_start))
  else
    return 0
  fi
  echo "waiting ${pause}s to start away from the five-minute marks" >&2
  sleep "$pause"
}

manifest_query() {
  query="SELECT 'alembic_version=' || version_num FROM alembic_version"
  for table in $tables; do
    query="$query UNION ALL SELECT '$table=' || count(*) FROM $table"
  done
  printf '%s;' "$query"
}

write_manifest() {
  compose exec -T db sh -c \
    'psql --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" --no-psqlrc --tuples-only --no-align --set=ON_ERROR_STOP=1 --command="$1"' \
    manifest "$(manifest_query)" | LC_ALL=C sort > "$1"
  test -s "$1"
}

if [ -z "${BACKUP_REMOTE:-}" ]; then
  echo "BACKUP_REMOTE must be configured (for example, s3:bucket/trader)" >&2
  exit 2
fi
if [ -z "${AGE_RECIPIENT:-}" ]; then
  echo "AGE_RECIPIENT must be configured" >&2
  exit 2
fi
bounded BACKUP_MAX_ATTEMPTS "$max_attempts" 1 5
bounded BACKUP_RETRY_DELAY_SECONDS "$retry_delay" 10 600
bounded BACKUP_QUIET_START_SECONDS "$quiet_start" 0 299
bounded BACKUP_QUIET_END_SECONDS "$quiet_end" 1 300
if [ "$quiet_start" -ge "$quiet_end" ]; then
  echo "BACKUP_QUIET_START_SECONDS must be less than BACKUP_QUIET_END_SECONDS" >&2
  exit 2
fi

mkdir -p -- "$backup_dir"

# Counts are taken before and after the dump; equal counts mean the manifest
# describes the dumped data. A write during the dump discards that attempt, and
# nothing from it is kept. Each retry starts again from a fresh pair of counts.
stage=snapshot
while :; do
  wait_for_quiet_moment
  write_manifest "$manifest_before"
  compose exec -T db sh -c \
    'pg_dump --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" --format=custom --no-owner --no-acl' \
    > "$plain_path"
  write_manifest "$manifest_after"
  test -s "$plain_path"
  if cmp -s "$manifest_before" "$manifest_after"; then
    break
  fi
  cleanup
  if [ "$attempt" -ge "$max_attempts" ]; then
    stage=changing
    echo "row counts changed during pg_dump on all $max_attempts attempts; backup discarded, nothing kept or uploaded" >&2
    exit 1
  fi
  echo "row counts changed during pg_dump (attempt $attempt of $max_attempts); backup discarded, trying again in ${retry_delay}s" >&2
  attempt=$((attempt + 1))
  sleep "$retry_delay"
done

stage=encrypt
age --recipient "$AGE_RECIPIENT" --output "$encrypted_path" "$plain_path"
age --recipient "$AGE_RECIPIENT" --output "$encrypted_manifest" "$manifest_after"
test -s "$encrypted_path"
test -s "$encrypted_manifest"
rm -f -- "$plain_path" "$manifest_before" "$manifest_after"

stage=upload
rclone copyto --immutable "$encrypted_path" "${BACKUP_REMOTE%/}/${name}"
rclone copyto --immutable "$encrypted_manifest" "${BACKUP_REMOTE%/}/${manifest_name}"

stage=done
printf 'encrypted_backup=%s\n' "$name"
printf 'encrypted_manifest=%s\n' "$manifest_name"

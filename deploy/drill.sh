#!/bin/sh

# Automated VPS restart drill for Issue #10. An agent or operator runs the
# phases in order, with a host reboot between `before-reboot` and
# `after-reboot`:
#
#   drill.sh deploy <commit-sha>   check out, rebuild, wait for health
#   drill.sh before-reboot         pause marker (a halt stays halted), row-count baseline, app restart check
#                                  (row counts are compared by table: see the comment above row_drift)
#   systemctl reboot               (only with owner approval for the window)
#   drill.sh after-reboot          post-reboot checks, restore the original kill-switch state
#   drill.sh backup                install the nightly backup and run it once
#   drill.sh status                print the kill-switch state and startup recovery status
#   drill.sh diagnose [N]          read-only report: kill switch and recovery, pending orders and
#                                  whether the venue knows them, the last N discrepancies with
#                                  values, and the last N fills' projected-versus-broker balance
#
# Operator tokens are read inside the app container from its own environment;
# they never appear on the host command line or in output. The drill refuses to
# run against a live or trade-capable configuration.
set -eu
umask 077

project_dir=${COMPOSE_PROJECT_DIR:-/opt/algorithmic-crypto-trader}
state_dir=${DRILL_STATE_DIR:-/var/lib/crypto-trader-drill}
failures=0

compose() {
  docker compose --project-directory "$project_dir" \
    -f "$project_dir/docker-compose.yml" \
    -f "$project_dir/deploy/docker-compose.vps.yml" \
    --env-file "$project_dir/.env" "$@"
}

# ok CMD... prints 0 when CMD succeeds and 1 otherwise, without tripping `set -e`.
ok() {
  if "$@" >/dev/null 2>&1; then echo 0; else echo 1; fi
}

check() {
  # check NAME RESULT DETAIL, where RESULT comes from ok
  if [ "$2" -eq 0 ]; then
    printf 'CHECK %s: PASS %s\n' "$1" "$3"
  else
    printf 'CHECK %s: FAIL %s\n' "$1" "$3"
    failures=$((failures + 1))
  fi
}

finish() {
  if [ "$failures" -eq 0 ]; then
    printf 'RESULT %s: PASS\n' "$1"
  else
    printf 'RESULT %s: FAIL (%s failed checks)\n' "$1" "$failures"
    exit 1
  fi
}

env_value() {
  sed -n "s/^$1=//p" "$project_dir/.env" | tail -n 1
}

require_paper() {
  mode=$(env_value TRADING_MODE)
  scope=$(env_value CREDENTIAL_SCOPE)
  if [ "${mode:-paper}" = live ] || [ "${scope:-none}" = trade ]; then
    echo "refusing: the drill runs only with a non-live, non-trade configuration" >&2
    exit 2
  fi
}

# api METHOD PATH ROLE [FIELD [NAME=VALUE...]] prints the JSON response, or one dotted
# field of it. NAME=VALUE pairs are sent as a form body.
api() {
  compose exec -T app python -c '
import json, os, sys, urllib.parse, urllib.request
method, path, role = sys.argv[1:4]
token = os.environ["OPERATOR_ADMIN_TOKEN" if role == "admin" else "OPERATOR_TOKEN"]
headers = {"x-operator-token": token, "accept": "application/json"}
form = [tuple(pair.split("=", 1)) for pair in sys.argv[5:]]
data = urllib.parse.urlencode(form).encode() if form else None
if data is not None:
    headers["content-type"] = "application/x-www-form-urlencoded"
request = urllib.request.Request(
    "http://127.0.0.1:8000" + path, data=data, method=method, headers=headers
)
body = json.loads(urllib.request.urlopen(request, timeout=10).read())
for key in sys.argv[4].split(".") if len(sys.argv) > 4 and sys.argv[4] else ():
    body = body[key]
if isinstance(body, list) and all(isinstance(line, str) for line in body):
    print("\n".join(body))
else:
    print(body if isinstance(body, str) else json.dumps(body, sort_keys=True))
' "$@"
}

# rearm_after_drill re-arms through the administrator review. It runs only when every
# drill check passed and the kill switch was running before the drill, so the pause
# being lifted is the drill's own marker and the checks stand in for the checklist.
rearm_after_drill() {
  api POST /operator/rearm admin state \
    checklist=cause_documented \
    checklist=mode_and_scope_confirmed \
    checklist=orders_resolved \
    checklist=broker_state_confirmed \
    checklist=recovery_and_reconciliation_clean \
    checklist=inputs_current \
    checklist=approval_obtained \
    "reason=Restart drill $(date -u +%Y-%m-%d): every drill check passed; lifting the drill's own pause marker under the owner's standing drill authorization"
}

# Cover every table backup-postgres.sh backs up. Every process start records one
# `restart` system event (#76) and the app saves one `heartbeat` an hour (app/heartbeat.py),
# so those two are counted apart (restart_events, heartbeat_events) and system_events counts
# every other event, so any other new row still fails the drill.
counts() {
  compose exec -T db sh -c \
    'psql --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" --no-psqlrc --tuples-only --no-align --set=ON_ERROR_STOP=1' <<'SQL' | LC_ALL=C sort
SELECT 'alembic_version=' || version_num FROM alembic_version
UNION ALL SELECT 'signals=' || count(*) FROM signals
UNION ALL SELECT 'risk_decisions=' || count(*) FROM risk_decisions
UNION ALL SELECT 'orders=' || count(*) FROM orders
UNION ALL SELECT 'fills=' || count(*) FROM fills
UNION ALL SELECT 'system_events=' || count(*) FROM system_events WHERE event_type NOT IN ('restart', 'heartbeat')
UNION ALL SELECT 'restart_events=' || count(*) FROM system_events WHERE event_type = 'restart'
UNION ALL SELECT 'heartbeat_events=' || count(*) FROM system_events WHERE event_type = 'heartbeat'
UNION ALL SELECT 'audit_notes=' || count(*) FROM audit_notes
UNION ALL SELECT 'market_candles=' || count(*) FROM market_candles
UNION ALL SELECT 'portfolio_snapshots=' || count(*) FROM portfolio_snapshots
UNION ALL SELECT 'positions_snapshot=' || count(*) FROM positions_snapshot
UNION ALL SELECT 'balances_snapshot=' || count(*) FROM balances_snapshot
UNION ALL SELECT 'equity_curve=' || count(*) FROM equity_curve
UNION ALL SELECT 'discrepancies=' || count(*) FROM discrepancies;
SQL
}

# A live paper app keeps writing to some tables on its own, so equal counts everywhere is the
# wrong test: on 2026-12-21 a clean drill failed on snapshot rows and the candle prune and left
# the kill switch paused. Each line gets the rule for what it is, and a line nobody has ruled
# on is exact, so a table added to `counts` later is strict until someone decides otherwise.
#   grow     rows the app appends on its own clock (broker snapshots, the equity curve, restart
#            and heartbeat events, and the signal and risk decision every trading cycle records,
#            refused while the kill switch is paused, at each five-minute candle close): the count
#            may rise, never fall
#   candles  the watch feed's retention-managed cache: any count, except emptied
#   exact    everything else: the migration version, orders, fills, audit notes, discrepancies,
#            and every system event except restart and heartbeat. Orders and fills stay exact so a
#            paused app that placed an order still fails the drill.
count_rule() {
  case $1 in
    signals | risk_decisions | portfolio_snapshots | positions_snapshot | balances_snapshot | equity_curve | restart_events | heartbeat_events) echo grow ;;
    market_candles) echo candles ;;
    *) echo exact ;;
  esac
}

# count_of FILE NAME prints NAME's value from a counts file, or nothing when the line is absent.
count_of() {
  sed -n "s/^$2=//p" "$1" | head -n 1
}

is_count() {
  case $1 in '' | *[!0-9]*) return 1 ;; esac
}

# rule_allows RULE BEFORE AFTER succeeds when the later value is allowed by the rule.
rule_allows() {
  case $1 in
    exact) [ -n "$2" ] && [ "$2" = "$3" ] ;;
    grow) is_count "$2" && is_count "$3" && [ "$3" -ge "$2" ] ;;
    candles) is_count "$2" && is_count "$3" && { [ "$3" -gt 0 ] || [ "$2" -eq 0 ]; } ;;
    *) return 1 ;;
  esac
}

# row_drift BEFORE-FILE AFTER-FILE prints one `name before->after` line for each count that broke
# its rule, in name order, and nothing when none did. A line present in only one file, or an
# empty file, counts as broken. It always succeeds, so the caller reads the output.
row_drift() {
  if [ ! -s "$1" ] || [ ! -s "$2" ]; then
    echo "counts unreadable"
    return 0
  fi
  { cut -d= -f1 "$1"; cut -d= -f1 "$2"; } | LC_ALL=C sort -u | while IFS= read -r name; do
    [ -n "$name" ] || continue
    before=$(count_of "$1" "$name")
    after=$(count_of "$2" "$name")
    if ! rule_allows "$(count_rule "$name")" "$before" "$after"; then
      printf '%s %s->%s\n' "$name" "${before:-missing}" "${after:-missing}"
    fi
  done
  return 0
}

# check_rows NAME BEFORE-FILE AFTER-FILE records the row-count check and names what moved.
check_rows() {
  drift=$(row_drift "$2" "$3")
  if [ -z "$drift" ]; then
    check "$1" 0 "row counts unchanged where they must be (snapshots, candles, restarts and heartbeats may grow)"
  else
    check "$1" 1 "$(printf '%s' "$drift" | tr '\n' ';')"
  fi
}

wait_healthy() {
  attempt=0
  while [ "$attempt" -lt 60 ]; do
    db=$(docker inspect --format '{{.State.Health.Status}}' "$(compose ps -q db)" 2>/dev/null || true)
    app=$(docker inspect --format '{{.State.Health.Status}}' "$(compose ps -q app)" 2>/dev/null || true)
    if [ "$db" = healthy ] && [ "$app" = healthy ]; then
      return 0
    fi
    attempt=$((attempt + 1))
    sleep 5
  done
  return 1
}

recovery_logged() {
  # Match the structured log entry, not a logging error that merely quotes the text.
  compose logs --no-color app 2>/dev/null | grep -q '"message": "startup recovery '
}

record_recovery() {
  status=$(api GET /operator/state operator recovery.status || echo unavailable)
  printf '%s\n' "$status" > "$state_dir/$1-recovery"
  check "$1-recovery" "$(ok recovery_ok "$status")" "status=$status"
}

recovery_ok() {
  [ "$1" = reconciled ] || [ "$1" = no_broker ]
}

# The newest migration in this checkout: the revision no other migration builds on.
# More than one head prints several lines, which fails the comparison below.
alembic_head() {
  revisions=$(sed -n 's/^revision = "\(.*\)"$/\1/p' "$project_dir"/alembic/versions/*.py)
  parents=$(sed -n 's/^down_revision = "\(.*\)"$/\1/p' "$project_dir"/alembic/versions/*.py)
  for revision in $revisions; do
    printf '%s\n' "$parents" | grep -qx "$revision" || printf '%s\n' "$revision"
  done
}

cd "$project_dir"
require_paper
# `diagnose` writes nothing, not even the drill's own state directory.
[ "${1:-}" = diagnose ] || mkdir -p -m 0700 "$state_dir"

case "${1:-}" in
  deploy)
    sha=${2:?usage: drill.sh deploy <commit-sha>}
    git fetch --quiet origin
    git checkout --quiet --detach "$sha"
    compose up -d --build --quiet-pull >/dev/null
    check deploy-health "$(ok wait_healthy)" "db and app healthy"
    check deploy-commit "$(ok test "$(git rev-parse HEAD)" = "$(git rev-parse "$sha")")" "$(git rev-parse --short HEAD)"
    migration=$(counts | sed -n 's/^alembic_version=//p')
    check deploy-migration "$(ok test "$migration" = "$(alembic_head)")" "alembic_version=$migration"
    check deploy-recovery-logged "$(ok recovery_logged)" "startup recovery line present"
    record_recovery deploy
    finish deploy
    ;;

  before-reboot)
    api GET /operator/kill-switch operator state > "$state_dir/original-kill-switch"
    # A pause never lowers a halt, so the marker is whichever stop state it leaves.
    api POST /operator/pause operator state > "$state_dir/marker-kill-switch"
    marker=$(cat "$state_dir/marker-kill-switch")
    counts > "$state_dir/before.txt"
    check baseline-counts "$(ok test -s "$state_dir/before.txt")" "$(wc -l < "$state_dir/before.txt") rows recorded"
    compose restart app >/dev/null
    check app-restart-health "$(ok wait_healthy)" "db and app healthy"
    state=$(api GET /operator/kill-switch operator state || echo unavailable)
    check app-restart-kill-switch "$(ok test "$state" = "$marker" -a "$marker" != running)" "state=$state"
    counts > "$state_dir/after-app-restart.txt"
    check_rows app-restart-rows "$state_dir/before.txt" "$state_dir/after-app-restart.txt"
    record_recovery app-restart
    finish before-reboot
    ;;

  after-reboot)
    test -s "$state_dir/before.txt" || { echo "run before-reboot first" >&2; exit 2; }
    check reboot-health "$(ok wait_healthy)" "containers restarted on their own and are healthy"
    volumes=$(docker volume ls --format '{{.Name}}' | grep -cE '_(postgres-data|kill-switch-data)$' || true)
    check reboot-volumes "$(ok test "$volumes" -eq 2)" "$volumes of 2 named volumes present"
    # A marker file from an older drill run means that run's pause produced `paused`.
    marker=$(cat "$state_dir/marker-kill-switch" 2>/dev/null || echo paused)
    state=$(api GET /operator/kill-switch operator state || echo unavailable)
    check reboot-kill-switch "$(ok test "$state" = "$marker" -a "$marker" != running)" "state=$state"
    counts > "$state_dir/after-reboot.txt"
    check_rows reboot-rows "$state_dir/before.txt" "$state_dir/after-reboot.txt"
    record_recovery reboot
    original=$(cat "$state_dir/original-kill-switch")
    if [ "$failures" -eq 0 ] && [ "$original" = running ]; then
      restored=$(rearm_after_drill || echo unavailable)
      check rearm "$(ok test "$restored" = running)" "state=$restored"
    else
      restored=$(api GET /operator/kill-switch operator state || echo unavailable)
    fi
    printf 'INFO kill switch left %s (was %s before the drill)\n' "$restored" "$original"
    printf 'INFO row counts:\n'
    sed 's/^/INFO   /' "$state_dir/after-reboot.txt"
    finish after-reboot
    ;;

  backup)
    for path in /etc/crypto-trader/backup.env /etc/crypto-trader/rclone.conf; do
      test -s "$path" || { echo "missing $path" >&2; exit 2; }
      chmod 0600 "$path"
    done
    install -d -m 0700 /var/backups/trader
    install -m 0644 deploy/systemd/crypto-trader-backup.service /etc/systemd/system/
    install -m 0644 deploy/systemd/crypto-trader-backup.timer /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now crypto-trader-backup.timer >/dev/null 2>&1
    started=$(date -u '+%Y-%m-%d %H:%M:%S')
    check backup-run "$(ok systemctl start crypto-trader-backup.service)" "backup service completed"
    output=$(journalctl -u crypto-trader-backup.service --since "$started UTC" --no-pager -o cat)
    dump=$(printf '%s\n' "$output" | sed -n 's/^encrypted_backup=//p' | tail -n 1)
    manifest=$(printf '%s\n' "$output" | sed -n 's/^encrypted_manifest=//p' | tail -n 1)
    check backup-artifacts "$(ok test -n "$dump" -a -n "$manifest")" "$dump $manifest"
    # A retried upload still completes; any error line means the setup needs attention.
    errors=$(printf '%s
' "$output" | grep -cE 'ERROR|Forbidden|AccessDenied' || true)
    check backup-log-clean "$(ok test "$errors" -eq 0)" "$errors error lines in this run's log"
    remote=$(sed -n 's/^BACKUP_REMOTE=//p' /etc/crypto-trader/backup.env | tail -n 1)
    listed=$(RCLONE_CONFIG=/etc/crypto-trader/rclone.conf rclone lsf "$remote" 2>/dev/null \
      | grep -cxF -e "$dump" -e "$manifest" || true)
    check backup-offbox "$(ok test "$listed" -eq 2)" "$listed of 2 artifacts present off-box"
    plaintext=$(find /var/backups/trader -type f ! -name '*.age' | wc -l)
    check backup-no-plaintext "$(ok test "$plaintext" -eq 0)" "$plaintext non-encrypted files left on disk"
    journalctl -u crypto-trader-backup.service --no-pager -o cat \
      | grep -qiE 'postgres(ql)?://|password|AGE-SECRET-KEY' && leaked=1 || leaked=0
    check backup-journal-clean "$(ok test "$leaked" -eq 0)" "no connection strings, passwords, or keys logged"
    check backup-timer "$(ok systemctl is-enabled --quiet crypto-trader-backup.timer)" "nightly timer enabled"
    finish backup
    ;;

  status)
    printf 'kill_switch=%s
' "$(api GET /operator/kill-switch operator state || echo unavailable)"
    printf 'recovery=%s
' "$(api GET /operator/state operator recovery.status || echo unavailable)"
    ;;

  diagnose)
    # Read-only. The app builds the report from its own stored rows and one order lookup per
    # pending order, and refuses to under live mode or a trade-capable scope. Nothing is
    # changed, no file is written, and the report names no secret, token, host, or address.
    limit=${2:-5}
    case $limit in
      '' | *[!0-9]*) echo "usage: drill.sh diagnose [count from 1 to 20]" >&2; exit 2 ;;
    esac
    report=$(api GET "/operator/diagnostics?limit=$limit" operator report) \
      || { echo "diagnose: the app did not return its report" >&2; exit 1; }
    printf '%s\n' "$report"
    ;;

  *)
    echo "usage: drill.sh deploy <sha> | before-reboot | after-reboot | backup | status | diagnose [N]" >&2
    exit 2
    ;;
esac

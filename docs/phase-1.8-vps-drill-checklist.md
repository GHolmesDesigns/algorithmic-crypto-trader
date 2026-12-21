# Phase 1.8 VPS drill

This drill produces the Issue #10 acceptance evidence:
- Compose startup;
- state recovery after an app restart and after a host reboot;
- encrypted backup creation;
- scratch-database restore verification.

An agent runs it under the "Agent-run infrastructure verification" rules in
[`AGENTS.md`](../AGENTS.md). The owner's part is a one-time setup in web pages
plus a yes before the reboot. See the
[deployment, backups, and restore runbook](phase-1.8-deployment-backups-restore.md)
for how each piece works.

## One-time setup

The paper deployment runs on an AWS Lightsail Ubuntu 24.04 instance with an
attached static IP. Its firewall allows only SSH, from the owner's address and
the Lightsail browser console. Backups go to a private, versioned S3 bucket in
the same account.

Owner steps, done in web pages:

1. **Agent SSH key.** Create the agent key on the owner's computer. The agent
   uploads its public half to Lightsail when it creates the instance.
2. **Backup storage login.** In IAM, create a user with only the policy below
   and an access key for "Application running outside AWS". Paste the key into
   the `rclone.conf` template the agent prepares. Never use an administrator's
   key. The agent copies the file to the VPS without opening it.
3. **GitHub secrets.** Under Settings → Secrets and variables → Actions, add:
   - `BACKUP_AGE_IDENTITY`: the backup unlock key file the agent generated.
     Keep a second copy in a password manager, because GitHub secrets cannot
     be read back and backups are unreadable without the key.
   - `BACKUP_RCLONE_CONF`: the same filled-in `rclone.conf` contents.

Backup storage policy. It can list the bucket and read or add objects under
`trader/`, and it cannot delete:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::<bucket>"},
    {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"], "Resource": "arn:aws:s3:::<bucket>/trader/*"}
  ]
}
```

`/etc/crypto-trader/backup.env` sets `RCLONE_S3_NO_HEAD=true`. On a versioned
bucket, rclone otherwise re-reads each upload by version ID, which needs
`s3:GetObjectVersion`, and logs a 403 before succeeding on retry. The Restore
drill workflow verifies each backup end to end instead.

The agent prepares a fresh instance with `sudo sh deploy/bootstrap-vps.sh`.
The script installs Docker, age, and rclone, adds swap, clones the repository,
and generates `.env` with random credentials that are never printed.

## What the agent runs

On the VPS, in `/opt/algorithmic-crypto-trader`:

```sh
sh deploy/drill.sh deploy <reviewed-commit-sha>
sh deploy/drill.sh before-reboot
systemctl reboot            # only after the owner says yes in chat
sh deploy/drill.sh after-reboot
sh deploy/drill.sh backup
sh deploy/drill.sh status    # kill-switch state and startup recovery status
sh deploy/drill.sh diagnose  # read-only report on a halt; see "Diagnosing a halt"
```

Each phase prints `CHECK <name>: PASS|FAIL …` lines and a final `RESULT`, and
exits non-zero on any failure. The drill:

- refuses to run in `live` mode or with trade-capable credentials;
- starts the `backup` phase's backup only in the quiet part of a five-minute bucket, so
  it can wait up to 150 seconds before the first dump and may retry a dump the app
  wrote into (see the [retry settings](phase-1.8-deployment-backups-restore.md#retries-and-the-failure-alert)).
  A retry prints `row counts changed during pg_dump (attempt N of 3)` and still
  ends in `RESULT backup: PASS` when a later attempt matches;
- reads operator tokens only inside the app container;
- pauses trading as a marker and checks that the pause survives the app restart
  and the reboot (a system that is already halted stays halted, and the drill
  checks that the halt survives instead);
- compares the migration version and every state table's row count across the
  app restart and the reboot, by what each table is (see
  [Row counts on a live app](#row-counts-on-a-live-app));
- restores the original kill-switch state only if every check passed. The
  restore goes through the administrator re-arm review: the drill confirms the
  seven checklist items and records a dated reason saying it lifted its own
  pause marker after every check passed. `CHECK rearm` fails the phase when
  that re-arm is refused, and the system stays paused. The pause and the re-arm are saved as
  kill-switch transitions in `system_events`, so its row count rises by one
  between deploy and `before-reboot`, and again after the re-arm.

On GitHub, the agent then runs the **Restore drill** workflow, either from the
Actions tab or by adding the `restore-drill` label to the pull request. The
workflow downloads the newest backup, restores it into a throwaway database,
and prints `restore_verified=1` when the migration version and row counts match
the backup's manifest. It also runs every Monday and fails if the newest backup
is more than 36 hours old.

## Row counts on a live app

The running app keeps writing to some tables on its own, so the drill does not
ask for equal counts everywhere. `before-reboot` takes a baseline just before the
app restart, and `CHECK app-restart-rows` and `CHECK reboot-rows` compare later
counts with it, one line at a time:

| Rule | Lines | Passes when |
| --- | --- | --- |
| Exact | `alembic_version`, `orders`, `fills`, `audit_notes`, `discrepancies`, and `system_events` (every event except `restart` and `heartbeat`) | the count is the same as the baseline |
| Grow only | `signals`, `risk_decisions`, `portfolio_snapshots`, `positions_snapshot`, `balances_snapshot`, `equity_curve`, `restart_events`, `heartbeat_events` | the count is the same or higher |
| Retention | `market_candles` | any count, except zero when the baseline was above zero |

- The reconciler saves broker snapshots about every five minutes, and the
  heartbeat is saved once an hour after each start, so a drill on a live app
  sees those tables grow, and a reboot that waits for the owner's yes can see
  heartbeats land in between.
- The trading loop runs a cycle at every five-minute candle close, even while
  the kill switch is paused, and each cycle records a signal and a risk decision
  per coin (a refusal while paused). A drill that crosses a candle close sees
  `signals` and `risk_decisions` rise, which is not a failure (2026-12-21: both
  rose by 2). `orders` and `fills` stay exact, so an order placed while paused
  still fails the drill.
- The watch feed deletes candles older than its 30-day retention at its first
  cycle after every start and hourly after that, so `market_candles` can fall
  by a few rows (16 on 2026-12-21) as well as rise.
- Anything else counts as exact: a line the drill does not know, a line missing
  from one file, an empty file, or a count that is not a whole number fails.
- A failing check names each line that broke its rule, for example
  `CHECK reboot-rows: FAIL orders 2->1;fills 4->5`, and the kill switch stays
  paused. Other events that happen to overlap a drill, such as a feed
  `disconnect`, also fail it on purpose; look at the event, then run the drill
  again.
- The `INFO row counts:` block printed after the reboot lists every count,
  including `heartbeat_events`.

## Restart rehearsal

The **Restart rehearsal** workflow runs the same drill on a disposable GitHub
runner with sample orders, fills, and portfolio snapshots. It covers what an
empty production database cannot show:

- sample state survives an app restart and a Docker daemon restart, the stand-in
  for a reboot;
- an encrypted backup of that state restores with matching row counts;
- an unresolved pending order halts trading on the next start.

It uses throwaway credentials and keys and needs no secrets. Run it from the
Actions tab or by adding the `restart-rehearsal` label to a pull request.

## Diagnosing a halt

`sh deploy/drill.sh diagnose [N]` is the sanctioned, read-only way to see why
trading halted. `N` is a whole number from 1 to 20 and defaults to 5. It asks the
app for `GET /operator/diagnostics` with the in-container operator token, the way
`status` does, and prints:

- the kill-switch state, the startup recovery status, and the last scheduled
  reconciliation result;
- every pending or unknown order by an eight-character reference (the first
  eight characters of its ID), with its age and whether the venue knows it
  (`found (<status>)`, `not found`, or the failure of the lookup). Up to five
  orders are looked up, one read each;
- the last `N` stored discrepancies with their kind, key, differing field, local
  and broker value, and the delta (broker minus local);
- the last `N` fills, each by an eight-character reference, with quantity, price,
  `quantity × price`, and fee. A fill's reference is the last eight characters
  of its ID, because a venue's trade IDs share a long prefix and differ at the
  end; it is the same in the fill row, the window, the itemized lines, and a fill
  discrepancy. Then the balance check for each reconciliation window they fell
  in: the broker's balance at the start, every fill's `quantity × price` and
  fee, the rounding to the venue's balance unit, the projected balance, the
  broker's balance at the end, and their difference. A window is the span
  between two stored broker snapshots, and a fill is placed in it by its
  recorded time, so this is a reconstruction from stored rows. The fee's asset
  is not stored, so it is taken to be the quote asset.

It changes nothing: the database is only read, the venue is only asked for an
order, no file is written (not even the drill's state directory), and the kill
switch is untouched. It refuses to run in `live` mode or with a trade-capable
credential scope, in the script and again in the app, and prints no secret,
token, host name, or address. Run it against a halt before re-arming, and paste
the output into the incident record with the date and commit under
**Owner-run verification**.

What the app log now says for the same halt:

| Event | Log line |
| --- | --- |
| Reconciliation divergence | One `reconciliation divergence: <kind> <key> field=<field> delta(broker-local)=<delta>` line per differing field. In `paper` it adds `local=` and `broker=`. In every other mode it carries no value. |
| Provider HTTP failure | `<operation> failed: ProviderHTTPError HTTP <status> path=<endpoint path> reason=<provider reason>`. Never a response body, header, or credential. |
| Order lifecycle | `order step=saved`, `lookup`, `order_new`, and `fill`, each once per order, with `ref=<8 characters>`. A fill carries `fill=<last 8 characters of its ID>`, its quantity, price, fee, and notional. |

## Pass criteria

- `RESULT deploy: PASS`, `RESULT before-reboot: PASS`,
  `RESULT after-reboot: PASS`, and `RESULT backup: PASS`.
- The Restore drill job succeeds with `restore_verified=1`, and the backup it
  restored is the one named by `CHECK backup-artifacts` (or newer).
- The Restart rehearsal job succeeds.

If any check fails, trading stays paused or halted. The agent reports the
failed checks and the owner decides the next step.

## Evidence comment

```text
OWNER-RUN VERIFICATION (agent-run with owner approval)
Commit: <reviewed-commit-sha>
UTC: <date/time>
Deploy: <RESULT line>; migration at the checkout's head; startup recovery <status>
App restart: <RESULT line>
Host reboot: <RESULT line>; kill switch left <state>
Backup: <RESULT line>; <dump.age name>, <manifest.age name>
Restore drill: <workflow run URL>; restore_verified=1; <N> checks
Secrets: none printed; no hostnames, IPs, bucket names, or tokens recorded
No provider writes or live-trading activation performed.
```

# Paper runtime and operator alerts

**Issue:** [#51](https://github.com/GHolmesDesigns/algorithmic-crypto-trader/issues/51)

**Scope:** prerequisite engineering for the #12 soak; no live-trading authorization

## Runtime path

With `TRADING_MODE=paper`, a configured paper broker, and
`PAPER_RUNTIME_ENABLED=1`, application startup now proceeds in this order:

1. recover persisted orders and broker-authoritative portfolio state;
2. start scheduled reconciliation and create its persistence-first
   `ExecutionEngine` and lock;
3. with `PAPER_ORDER_QUANTITIES` set, read each symbol's order rules from the
   broker, then backfill a bounded five-minute Coinbase history window; when
   either is unavailable, serve without the feed and keep retrying (see below);
4. start the public Coinbase WebSocket for ticker and candle updates; and
5. for every newly closed live candle, validate the contiguous history, require a
   fresh public quote, and pass `MarketState` to the existing
   `MovingAverageCrossStrategy` and `TradingCycle`.

The cycle reuses the reconciler's execution engine and lock. No order can land
mid-reconciliation. Signals and risk decisions use the SQL audit store; orders
are persisted before provider submission. A disconnect drops its in-progress
bucket, gap-fills only closed buckets through bounded REST pages, and resumes
without replaying a stale signal.

Coinbase's candle endpoint also returns the bucket that starts at the request's
end, which during a gap fill is the bucket still in progress. Seconds after a
five-minute boundary its prices can briefly break the candle rules (for example
a high below the open). The REST client skips any bucket outside the requested
window before reading it, so that bucket can no longer fail the gap fill. Before
#198 it did: on 2026-12-02 at 18:40 UTC one such gap fill stopped the market-data
task and halted trading. A closed bucket that cannot be read still fails the gap
fill and halts, as below. Bars that are missing or unreachable wait instead
(issue #214, below).

Backtest, replay, and live modes do not start this runtime. This card does not
change the live-mode guards or authorize Coinbase order placement.

## Fail-closed behavior

- No configured broker: runtime remains disabled and the strategy heartbeat is
  unhealthy.
- Missing or stale public quote, incomplete/non-contiguous candles, or candle
  persistence failure: that candle does not reach `TradingCycle`; the runtime is
  degraded and alerts once per active condition.
- Invalid runtime or alert configuration: startup fails before HTTP service.
- Market history that cannot be loaded at startup (a missing five-minute candle,
  an empty page, a REST error or timeout, or a failure to save the candles): the
  app still starts, so the operator surface, the kill switch, and scheduled
  reconciliation work. The feed is not started, and only the feed drives
  `TradingCycle`, so no order can be placed. The runtime is `failed`, the
  heartbeat is unhealthy, and one critical `market_history_unavailable` alert is
  routed. The load is retried every 60 seconds over the newest window, and the
  feed starts only when every symbol's whole window is contiguous; an `info`
  `market_history_loaded` alert then says so and names the kill-switch state.
  A missing candle leaves the default 50-bar window after about 4 hours 10
  minutes, if Coinbase does not fill it in first. The kill switch is not tripped
  and never re-armed: if it was running, trading resumes by itself, and if it was
  paused or halted, it stays that way until the operator re-arms it. The owner
  chose waiting over halting on 2026-12-07 (issue #204). Before that fix the
  failure ended startup, so the container restarted in a loop with no dashboard,
  kill-switch API, or reconciliation. A symbol in `PAPER_SYMBOLS` that Coinbase
  does not list looks the same and never clears: correct the setting and restart.
- Bars that cannot be loaded after the live feed drops, because of an outage (a
  missing candle, an empty page, a gap or an implausible price jump in the
  series, a timeout or connection error, an open circuit or exhausted request
  budget, or HTTP 5xx, 408 or 429): the same as missing history at startup. The
  feed stops, one critical `market_history_unavailable` alert says it dropped,
  and no order can be placed. The load is retried every 60 seconds, and the feed
  starts again by itself once every symbol's window is contiguous, with no app
  restart; `market_history_loaded` then names the kill-switch state. The kill
  switch is not tripped and never re-armed on this path. A later outage alerts
  again. The owner chose resuming over halting on 2026-12-19 (issue #214),
  after a Coinbase maintenance window left no candles for two hours and the feed
  stayed down until a manual restart. Anything else that fails the gap fill still
  halts, as an unexpected task exit does: a bar that breaks the candle rules, a reply
  that is not candle data, a rejected request (other HTTP 4xx), or a failure to
  save the candles or the gap-fill record.
- Exchange order rules that cannot be read at startup for a reason that may clear
  on its own (a timeout, a connection error, an open circuit, or HTTP 5xx, 408 or
  429): the same as missing history above, with a critical
  `exchange_rules_unavailable` alert and then an `info` `exchange_rules_loaded`
  one, or the history's alerts if the history is missing next. This applies only
  with `PAPER_ORDER_QUANTITIES` set; otherwise the rules are never read. Every
  symbol's own rules must be read before the feed starts, and until then the risk
  gate has no limits to approve any order with. The owner chose waiting over
  refusing to start on 2026-12-07 (issue #206). Two limits:
  - A full broker outage during a start also fails startup recovery, which halts
    the kill switch as before, so trading then waits for a re-arm.
  - While only the rules are unreadable, the retries can hold open the circuit
    breaker that reconciliation shares. A long outage of that kind can make
    reconciliation unavailable and halt trading.
- Exchange order rules that must be refused still refuse to start: the broker
  publishes none (which includes a coin that is not open for trading), a quantity
  does not fit, the request is rejected (HTTP 4xx), or the answer is unusable.
  When a retry finds one after an outage, the app is already up: it stays up
  without trading, stops retrying, and routes a critical `paper_runtime_refused`
  alert. The next start refuses as usual.
- Unexpected market-data task exit: the persistent kill switch trips to
  `HALTED`, the heartbeat becomes unhealthy, and a critical alert is routed.
  The task does not restart itself: re-arming the kill switch alone does not
  resume trading, and the app must be restarted to start the feed again. The
  `paper market-data runtime stopped` log line carries an `exception` object
  with the error type, the types that caused it, and the code location it was
  raised from. The exception's message and traceback are never logged.
- An unexpected exception escaping `TradingCycle` also trips `HALTED`; the
  alert requires broker-state review because submission may already have begun.
- A trading-cycle halt routes a critical alert. Reconciliation divergence and
  unavailability continue to route through the same `OperatorState`.
- A market-data reconnect storm is a warning when three or more disconnects
  occur within five minutes. The alert repeats no more often than every 15
  minutes while the storm persists. Disconnects stay counted across healthy
  periods and leave the five-minute window by age only, so a feed that drops
  every minute still raises the alert. The alert clears when the stream has
  received heartbeats continuously for 60 seconds and fewer than three
  disconnects remain in the window. The stream reports health once per
  connection, so the check repeats on each closed live candle while the
  connection stays up; a storm that ends with one stable connection clears once
  its disconnects age out of the window. The reconnect delay also
  returns to its one-second base after that healthy period; repeated failures
  still back off to the 30-second ceiling.
- After a heartbeat timeout the feed reconnects once: the new connection is
  judged only on its own heartbeats, so it is not dropped as stale because the
  connection before it went quiet (issue #200). It reports healthy after its own
  60-second window, which clears the disconnected alert and, once the window
  holds fewer than three drops, the storm alert. Before this fix every reconnect
  after a timeout was dropped within a second until the app was restarted
  (2026-12-03).
- Alert delivery failure is recorded as `failed` for that destination. Tokens,
  passwords, topic URLs, and recipient addresses are not placed in alert text or
  logs.

## Alert destinations

Phone push uses an explicitly configured HTTPS ntfy topic. Email uses SMTP with
STARTTLS by default. Both may be enabled; one failing destination does not stop
the other.

Reconnect-storm defaults are bounded and can be overridden in the protected
deployment environment:

```text
PAPER_RECONNECT_STORM_THRESHOLD=3
PAPER_RECONNECT_STORM_WINDOW_SECONDS=300
PAPER_RECONNECT_STORM_ALERT_INTERVAL_SECONDS=900
PAPER_RECONNECT_HEALTHY_SECONDS=60
```

The Soak & readiness daily digest marks a UTC day with a rolling-window storm
as **Reconnect storm review** and keeps that day incomplete. The raw disconnect
count remains visible, but it is never treated as a passing soak day. Review
the System events rows for the bounded reason kind and note, confirm that REST
gap fill completed, and keep the paper runtime in its existing fail-closed
state. Do not re-arm a halt or change trading configuration merely to silence
the alert; escalate a persistent storm through the incident runbook.

Minimum ntfy configuration:

```text
ALERT_NTFY_TOPIC_URL=https://your-ntfy-host.example/private-topic
ALERT_NTFY_TOKEN=REPLACE_WITH_TOKEN_IF_REQUIRED
```

Minimum email configuration:

```text
ALERT_SMTP_HOST=smtp.example.com
ALERT_SMTP_PORT=587
ALERT_SMTP_STARTTLS=1
ALERT_EMAIL_FROM=trader@example.com
ALERT_EMAIL_TO=operator@example.com
```

If the server requires authentication, set both `ALERT_SMTP_USERNAME` and
`ALERT_SMTP_PASSWORD`. Keep every real value in the protected deployment
environment, never in Git or issue comments.

## Nightly backup failure

The nightly encrypted backup (`deploy/backup-postgres.sh`) sends one alert when a
run has finally failed (issue #216). It retries a dump whose row counts changed
up to three times, away from the five-minute marks, and alerts only after the
last attempt, or at once for any other failure: the copy, encryption, the upload,
or a missing or invalid backup setting.

- Condition `backup_failed`, severity `warning` (an ordinary push, not the urgent
  one a halt uses). The text says that trading is not affected and that earlier
  backups are untouched.
- It goes to the same phone push and email destinations as every other alert. The
  host script runs `python -m app.backup_alert <reason>` inside the app container
  with `docker compose exec`, so the alert settings stay in the container's
  environment and never reach the host script, its unit or `backup.env`.
- The reason is one of `rows_changed`, `dump_failed`, `encrypt_failed`,
  `upload_failed`, `settings` or `failed`, and the command writes the text itself.
  No setting value, token, address or file name is placed in the text, the
  command's output or the journal.
- Exit status of the command: 0 when at least one destination was sent, 2 for
  invalid alert settings, 3 when no destination is configured, 4 when every
  destination failed. The backup script reports a failed alert in the journal and
  keeps its own exit status.
- It is a separate process, so it is not added to the dashboard's alert list, and
  it cannot be sent while the app container is down.

## Operator evidence

`/operator/state` and the server-rendered dashboard expose:

- runtime status and detail;
- last cycle status and timestamp;
- reviewed strategy version and heartbeat; and
- each alert's per-destination delivery result.

`/health` remains liveness-only. It does not prove that the feed, strategy,
broker, or alerts are healthy.

## Verification boundary

Automated tests use scripted candles, local stores, `httpx.MockTransport`, and a
fake SMTP server. They do not contact an exchange or notification provider. A
deployment of the final reviewed head, an end-to-end notification to the
owner's chosen destination, a real WebSocket disconnect, and elapsed 72-hour /
30-day evidence remain operator or soak verification, not local-test claims.

# Phase 1.7 operator surface

The operator surface is an authenticated, server-rendered view of trading state
and emergency controls. It is deliberately provider-neutral and accepts an
optional `BrokerInterface` and alert sinks from the application boundary.

## Authentication and authorization

- `OPERATOR_TOKEN` is required for operator access.
- `OPERATOR_ADMIN_TOKEN` is optional. When configured, re-arm requires the admin
  token while pause and emergency stop remain available to the operator token.
- `GET /operator/login` and its form POST establish an HttpOnly, SameSite
  session cookie. The dashboard never places a token in an HTML form action or
  rendered page. Header authentication (`x-operator-token`) remains available
  for API clients; a header request receives no cookie.
- `POST /operator/logout` revokes the session on the server and clears its
  cookie, so even a copy of the cookie is refused afterwards. Revocations are
  held in memory until the session would have expired; a restart forgets them,
  by which point the signed-out browser has already dropped its cookie.
- A `token` query parameter is refused with `400` on every authenticated route
  (decision for issue #60). Query tokens end up in browser history, proxy logs,
  and referrers, and no browser flow or script needs them: the browser uses the
  form and cookie, and scripts, including `deploy/drill.sh`, use the header.
- `GET /health` is liveness-only and does not expose trading state. Detailed
  health and strategy heartbeats require operator authentication.

## State and degraded behavior

`GET /operator` renders the dashboard, and `GET /operator/fragment` returns its
body without the page shell. The page does not refresh itself. `GET /operator/state` returns the same state as JSON.
The view includes trading mode, strategy version, application and broker
connectivity, strategy heartbeats, kill-switch state, balances, positions, today's P/L
(or why it is unavailable), orders, fills, signals, alerts, and errors.

When the broker cannot be read, the surface reports `unavailable`, preserves any
previous values only as explicitly-labelled last-known data, and records a
redacted error condition. It never presents stale broker data as a current
successful refresh and never includes provider payloads or credentials.

### UTC clock in the safety bar

The safety bar shows the server's UTC time to the second, in the page's stamp format
(`YYYY-MM-DD HH:MM:SS UTC`), so every "x min ago" and "as of" time can be read against it
(#163). It sits in the bar, not in the controls group, so PAUSE and EMERGENCY STOP keep their
markup, size and place in every kill-switch state.

- **Server anchor.** The template renders the server's time at render as a `<time>` element
  and as `data-server-epoch-ms`. `api/static/dashboard/utc-clock.js` computes `offset =
  server time - Date.now()` once, at load, and shows `Date.now() + offset` on each whole
  second of server time. A wrong device clock or time zone cannot change what is shown. The
  only error is the delay between the server rendering and the browser running the script.
- **Without JavaScript**, or when the anchor cannot be read, the stamp stays as rendered and
  is labelled **At page load**, so it does not look live. With the script it reads **Now**.
- **Accessibility.** The `<time>` element is named "UTC time at page load", and "Current UTC
  time" once it is live. It is not a live region, so a screen reader is not interrupted each
  second. Its colours inherit the bar's tokens in light and dark.
- **Layout.** The clock never joins the controls group. Below 45em it is its own line in the
  flowing bar, and the controls stay fixed at the bottom of the screen. From 45em it takes a
  row under the safety text, so the controls keep their place. From 110em it takes its own
  column left of the controls.
- **Network.** The script is served from `/operator/static/utc-clock.js?v=<hash of the file>`
  with immutable caching, like the Markets module. It makes no `fetch`, WebSocket, beacon or
  storage call, and writes no markup. This card adds no Content-Security-Policy and loosens
  none; the dashboard has none, and the Markets page keeps its own.
- **Scope.** The safety bar exists only on the dashboard, so no other operator page shows the
  clock. `GET /operator/fragment` includes the stamp but not the script, so it reads **At page
  load**. The dashboard does not refresh itself, and every age on the page is still measured at
  page load.

### Appearance (#177)

System ends with an Appearance section: Light mode, Dark mode or Follow device. The choice is
kept in the browser (`localStorage`, `act.operator.appearance.v1`) and nowhere else: no route
accepts it, nothing is saved on the server, and choosing runs no request. See
`docs/operator-appearance-c004-v1.md`.

- **Script.** `api/static/dashboard/operator-appearance.js` is served from
  `/operator/static/operator-appearance.js?v=<hash of the file>` with immutable caching and no
  login, so the sign-in page honours the choice too. It loads in the `<head>` without `defer`
  so `data-theme` is set before the first paint. It sets or clears only `data-theme` on `<html>`.
- **Palette.** `operator.css` keeps one dark token list for the device query and one for
  `data-theme="dark"`; `:root:not([data-theme="light"])` keeps a dark device from overriding an
  explicit Light choice.
- **Failures.** Without JavaScript, or with storage denied or corrupt, the pages follow the
  device. This card adds no Content-Security-Policy and loosens none.

### Average price of a position

Gemini and Coinbase build positions from balances and report no cost basis, so a
position's `average_price` is `null`. The Positions table shows **not known** with a
short reason by default. When the fills this system saved account for the whole held
quantity it shows their size-weighted average instead, labelled **from our fills**
(#162). A price the venue reports always wins and carries no label.

- The figure is read from the saved `fills` table and the symbol and side of the
  linked order, so a restart does not blank it. Fills are walked in `(occurred_at,
  fill id)` order, the same order `apply_fills` uses. A buy sets the average to
  `notional / quantity` and fees are left out of it. A sell reduces the quantity and
  keeps the average. A sell that takes the quantity below zero means earlier units came
  from outside our fills, so the quantity is clamped to zero and the walk restarts
  after it.
- It is shown only when the walk ends on exactly the broker's quantity. A position with
  no fills (for example a pre-funded balance), one that includes units the fills do not
  cover, and one where the fills record more units than the broker holds all stay
  **not known**, with the reason beside it. A partly computed price is never shown, and
  neither is zero.
- The `fills` table does not store the asset a fee was charged in. The walk is tried
  with the fee charged in the quote asset (nothing leaves the held quantity) and in the
  base asset (the fee is netted out of the held quantity). Only a reading that ends on
  the broker's exact quantity counts, so the fee asset is established by the venue's own
  number rather than assumed. When neither reading matches, the price is not known.
- A failed read of the table shows **not known** with the reason "our saved fills could
  not be read". The balances and positions still refresh.
- It is a display value. `/operator/state` carries it as `cost_from_fills` beside each
  unpriced position, and `average_price` stays exactly what the broker reported. It is
  never written to the database, and reconciliation, equity and the risk inputs do not
  read it. Rendering the dashboard writes nothing.

## Controls and alert delivery

- `POST /operator/pause` sets the persistent kill switch to `paused`; it never
  lowers `halted`.
- `POST /operator/emergency-stop` sets it to `halted`.
- Each control, and sign-out, ends on a server-rendered result page (or JSON for
  a client that does not accept HTML): the action, resulting state, whether it
  changed, the UTC time, the acting role, the next safe step, and a return link.
- `GET /operator/rearm` is the administrator re-arm review. It repeats the
  startup recovery, reconciliation, pending or unknown order, and strategy
  heartbeat warnings, lists recent kill-switch changes, and shows the seven
  checklist items from the user manual as required checkboxes with a required
  cause-and-approval reference.
- `POST /operator/rearm` requires the administrator role. The server refuses,
  with the kill switch unchanged, a re-arm missing any checklist item or the
  reference (`422`), from an operator (`403`), or whose transition cannot be
  saved (`503`). The reference is redacted before it is saved.
- `POST /operator/orders/close` (issue #119) requires the administrator role and
  closes one `pending_submit` or `unknown` order the venue never received. Under
  the trading lock it asks the venue for the order by `client_order_id`, then for
  its fills, and closes the order (status `canceled`, with an
  `order_closed_never_received` event in `system_events` written in the same
  transaction) only when the venue answers not-found and returns no fill. It
  refuses, with the order unchanged, an incomplete request (`422`), an unknown
  order (`404`), an order that is not pending or unknown, or one the venue has a
  record of or fills for (`409`), any failed lookup, including a reply that makes no
  sense (`502`), and a closure that
  cannot be saved (`503`). It can only read from the venue, never changes the
  kill switch, tells the scheduled reconciler to stop tracking the order, and
  alerts on a close and on a refused attempt. The dashboard lists the saved
  pending or unknown orders, with a form for each, for an administrator.
- `POST /operator/alerts/dismiss` (issue #141) requires the administrator role
  and marks the alerts the page showed as dismissed. The request carries
  `through`, the alert count on that page, so an alert that arrived after the page
  rendered stays new. Alerts are kept, never deleted: each gets the dismissing role
  and time, the Overview Alerts tile and its summary count only alerts not
  dismissed ("0 new" once all are), and dismissed alerts stay listed under
  "Dismissed". A dismissed alert's failed delivery stays on its row but no longer
  colors the tile. One `alerts_dismissed` event (role, count, and the newest
  alert's time; no alert text) is saved to `system_events` first, and the request
  answers `503` with every alert still new if it cannot be saved. It refuses a
  missing or non-numeric `through` (`422`) and an operator (`403`); dismissing
  nothing new answers `{"dismissed": 0}` and saves nothing. Alerts are held in
  memory, so a restart still clears the list; there is no per-login marker. It
  never touches the kill switch, the errors, or what was sent to the alert
  destinations.

## Kill-switch history

Every transition is saved to `system_events` (`event_type`
`kill_switch_transition`) with its previous and new state, the acting role
(`operator`, `admin`, or `system`), whether it was automatic, the reason, the
confirmed checklist for a re-arm, and the UTC time. The service lifespan attaches
this journal before startup recovery, so a recovery halt is saved, and loads the
recent history, which `/operator/state` returns newest first under
`risk.transitions`.

A stop never waits on the database: it takes effect and persists to the state
file first, and a save that fails is retried with the next transition. A re-arm
is saved first, together with any unsaved earlier transitions, and is refused
when that fails or no journal is attached.
- The `AlertRouter` fans out an alert to the explicitly injected phone-push and
  email sinks and records per-destination delivery status. Automated tests use
  deterministic recording sinks; no provider writes occur by default.

## Operational history

Issue #61. Authenticated, read-only views of the persisted audit tables. Each
route is a GET that answers JSON, or HTML when the request accepts `text/html`.

### Activity lineage (C005, issue #178)

The Activity module shows bounded persisted records. It is not a live broker
check, and process-local activity remains on Overview. Open an order's stable
client-order-ID link to rebuild its signal, risk decision, order, and fills
after navigation or a restart. Timestamps identify when each fact was saved.

`pending_submit` and `unknown` orders say their submission outcome is
unverified and direct the operator to inspect the same client order ID. The
lineage links to System's saved-order review and bounded diagnostics; an
administrator's existing close-order control remains on System. No retry or
other order action is added to Activity. Zero locally recorded fills on an
unresolved order do not establish that the broker has no fills. Empty history,
missing lineage, and unreadable history retain their separate states. The
existing event, risk-decision, and fill subviews, filters, and pagination remain
available.
See `docs/operator-activity-c005-v1.md` for both-theme desktop and mobile
captures from the synthetic fixture.

| Route | Shows |
| --- | --- |
| `/operator/history/orders` | Orders with their fills; each order expands into its lineage. |
| `/operator/history/orders/{client_order_id}` | One order's lineage: signal, risk decision, order, fills, and named gaps. |
| `/operator/history/signals` | Signals with their risk decision and order, and why no order was placed. |
| `/operator/history/risk-decisions` | Approvals and refusals with the failed gate and reason. |
| `/operator/history/risk` | The latest refusal, refusals grouped by the 17 ordered gates (`risk.engine.RISK_GATES`), and kill-switch history. |
| `/operator/history/discrepancies` | Reconciliation differences: entity, key, which fields differ, and the safety action. |
| `/operator/history/events` | System events; a kill-switch transition shows its known fields. |

Filters cover symbol, order status, time window, strategy version, failed risk
gate, correlation ID, and client order ID, where each applies. A refusal the
trading cycle records before the gates (`risk_inputs`) and any gate this build
does not recognise are counted separately from the 17.

**Bounds.** A window is `1h`, `24h` (default), `7d`, or `31d`, or `since` to
`until`, and never longer than 31 days. A page is 1 to 100 rows (default 25),
newest first, continued by a `before` cursor that keeps the first page's
`until`. Nested fills are capped at 50 per order, with the full count and filled
quantity reported. A wider window, a larger page, or an unknown, repeated, or
malformed parameter is refused with `422` before anything is read.

**Absence.** `200` with `"total": 0` means nothing was recorded in the window.
`503` means the history is not configured in this process or could not be read,
and the page says it is not a zero. Inside a lineage, a missing signal or risk
decision reads "not recorded", and gaps reuse `execution.audit.OrderLineage`.

**Safety.** The read model holds a session factory and nothing that reaches a
broker; no route can submit, cancel, or retry an order. Discrepancy payloads stay
in the database: only the names of the fields that differ are returned. Events
return only a kill-switch transition's from, to, actor, automatic flag, reason,
and known checklist items. Free-text reasons pass through `redact_free_text`.
`pending_submit` and `unknown` orders carry status-specific next steps. An
`unknown` submission explicitly says its outcome is unverified and must be
checked by client order ID before any retry. Neither status suggests a generic
retry, and missing recorded fills are not treated as a broker answer.

**Indexes.** Migration `0006_history_indexes` indexes each time column the lists
window on, the lineage joins (`orders.signal_id`, `orders.risk_approval_id`,
`fills.order_id`), correlation-ID lookups, and `system_events(event_type,
created_at)`. Its upgrade and downgrade are tested, and a test checks that every
history query searches an index. The restart rehearsal reads a lineage back
after the app and Docker restarts.

## Trends

Issue #62. `/operator/history/trends` counts persisted rows per time bucket over
one window, as JSON or, when the request accepts `text/html`, as a page of
server-drawn SVG charts. It is authenticated, GET-only, and linked from the
history navigation and the dashboard's System health block.

| Chart | Source | Counts |
| --- | --- | --- |
| Reconciliation runs | `portfolio_snapshots` where `source = 'broker'`, by `recorded_at` | Completed reconciliations, at startup and on schedule. Each saves the broker's state once. A run that could not read the broker saves nothing and is not counted; the dashboard counts those since the process started. |
| Discrepancies by type | `discrepancies`, by `created_at` | One series per entity type (`order`, `fill`, `position`, `balance`), plus any type this build does not recognise. |
| Risk refusals by gate | `risk_decisions` where `approved` is false, by `decided_at` | One series per ordered gate, in `risk.engine.RISK_GATES` order, then `risk_inputs`, then any unrecognised or missing gate. |
| Uptime and freshness | none | **Not started.** Heartbeats, market-data state, and broker check times live only in the running process. Persisted candles cannot stand in: backfilled and live candles share one source name, and a backfilled candle's receipt time says when a gap was filled. |
| Equity and day P/L | none | **Not started.** The equity snapshots are saved (#100) and the dashboard shows today's P/L from them (#154), but a chart of the stored points is not built. Rows in `equity_curve` are not charted. |

**Bounds.** `window` is `24h` (default, 24 hourly bars), `7d` (28 six-hour bars),
or `30d` (30 daily bars). Bars align to UTC hours or days, and the last bar is the
current one, still in progress. `trends_query` refuses any window longer than 30
days or 30 bars, whatever the table offers. Any other window, a repeated window,
or any other parameter gets `422` before anything is read.

**Aggregation.** The database counts: each chart reads one indexed time range
(`ix_portfolio_snapshots_source_recorded_at`, `ix_discrepancies_created_at`,
`ix_risk_decisions_decided_at`) and returns one row per bucket and series. The
bucket is a `CASE` over the edges, computed in a subquery, because PostgreSQL
with server-side parameters cannot match a `GROUP BY` expression to the select
list's. Bucket `i` covers `edges[i]` up to, not including, `edges[i + 1]`, so a
row on an edge is counted once, in the later bucket. No schema change was needed.

**Zero, unavailable, not started.** A window that holds no rows reads "0 …
recorded in this window" and draws no axis. A read that fails, or a process
without the history database, answers `503` and each chart says "Not available",
never zero. A chart without a producer says "Not started" and why, on both the
`200` and `503` pages, and never draws an axis.

**Presentation.** Every series is drawn in one neutral ink (`--chart-ink`); green
and red stay reserved for system health. Each chart's SVG has `role="img"` and a
summary, and a table with the same counts follows it. In the discrepancy and
refusal tables, each period links to its records in the history list, whose
`until` stops one microsecond before the next bucket. There is no JavaScript and
no external resource.

**Safety.** Read-only. `SqlAlchemyTrends` holds a session factory and nothing
that reaches a broker. Only the time column and the series key leave the
database; payloads, reasons, and amounts do not.

## Research and replay workspace

Issue #64. `/operator/research` is an authenticated, server-rendered workspace
for bounded historical research. It exposes only repository-approved,
deterministic candle fixtures and two versioned reference strategies. A dataset
record includes its symbol, interval, window, approval note, and content digest.
The catalog is not a provider download surface and does not accept uploads.

The run form configures backtest or replay mode, initial cash, quantity, maker
and taker fees, spread, slippage, fee asset, and walk-forward training, test,
step, and sealed-holdout bars. A backtest uses `strategy.backtest.Backtester`;
a replay uses `app.replay.ReplayRunner` with `SimulatedBroker` and the same
cost assumptions. Neither path receives an application broker, database
session, credential, or network client.

Jobs are queued in memory and run in worker threads. The server caps each
dataset at 5,000 candles, each request at 24 walk-forward windows, and the
workspace at two active jobs and 24 retained jobs. A job never runs on the
trading loop, and a process restart intentionally forgets these research
records. The report includes the backtest's mandatory metadata, equity,
drawdown, exposure, distribution, trade count, yearly and regime breakdowns,
strategy version and hash, plus replay fills/refusals and parity when selected.

Every page and export says **Past results are not a promise of profit**. The
export is a whitelist-based JSON record: it contains the selected report and
assumptions, but no candle payload dump, provider response, credential,
recipient, or infrastructure identifier. Comparison accepts up to five
completed run IDs and compares strategy version, dataset, run type, final
equity, return, drawdown, exposure, and trade count.

| Route | Capability |
| --- | --- |
| `/operator/research` | Approved dataset catalog, run form, recent jobs, and comparison links. |
| `POST /operator/research/runs` | Queue one bounded backtest or simulator replay; JSON returns `202` with the job record. |
| `/operator/research/runs/{run_id}` | Read one queued, running, failed, or completed run. |
| `/operator/research/compare?run=...` | Compare up to five completed versioned runs. |
| `/operator/research/runs/{run_id}/export` | Download one completed, redacted JSON report. |

All research routes are authenticated. Invalid datasets, oversized windows,
too many walk-forward windows, and a full active queue are refused before the
job is started. Research is read-only with respect to providers and trading
controls.

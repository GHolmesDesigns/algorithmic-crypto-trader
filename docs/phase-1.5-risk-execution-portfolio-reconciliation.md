# Phase 1.5 risk, execution, portfolio, and reconciliation

This package adds the safety boundary required before any order-capable venue adapter.

## Contracts

- `risk.engine.evaluate` evaluates the gates in order and returns a `RiskApproval`; any absent or unsafe input refuses the order.
- `execution.ExecutionEngine` writes a `PENDING_SUBMIT` record before calling a broker. The deterministic `OrderRequest.client_order_id` is the idempotency key and the store enforces uniqueness.
- Unknown or pending submissions are resolved by querying the broker by client order ID before a retry. A persistence failure raises before any broker call.
- `risk.kill_switch.KillSwitch` persists `RUNNING`, `PAUSED`, and `HALTED`, reads environment/file actuation, and does not automatically re-arm `HALTED`. The flags can pause or halt but never re-arm, and an unreadable flag halts ([Phase 1 gate](phase-1-gate-acceptance.md)).
- The exposure gates limit what a buy adds; a sell is checked only against the held position, and shorting is refused.
- `portfolio.reconciliation.Reconciler` treats broker orders, fills, positions, and balances as authoritative. Any divergence emits an alert callback and trips the kill switch before new entries.
- The operator endpoints are authenticated and work as ordinary POST form actions, so they do not depend on JavaScript.

## Orders the app did not place

The reconciler compares each balance's `available` and `hold` exactly. The expected state from `portfolio.ledger.apply_fills` moves `available` only for fills the app recorded. It carries `hold` over from the last broker snapshot. Any account activity the app did not place therefore halts trading at the next scheduled reconciliation:

- **A resting limit order:** before anything fills, the venue moves a sell's coins, or a buy's dollars plus any fee reserve, from available to hold. Positions count coins on hold (#41), so a resting sell is a balance difference, not a position difference.
- **Its fills and its cancellation:** each one changes the balances again; a cancellation returns the hold to available.
- **A manual trade, or the owner-run Gemini Sandbox check** (`probes/gemini_sandbox_lifecycle.py`), when either runs against the account the app watches.

Each halt raises a `reconciliation_divergence` alert, and the broker's record becomes the new baseline. An order that is still resting and unchanged therefore passes the following run. The app's own orders do not rest: the trading loop sends only market orders, and Gemini caps them as immediate-or-cancel.

This is deliberate. On 2026-09-27 the owner chose to keep the exact check (#43). The rejected alternatives were projecting holds for the app's open orders, whose fee reserves differ by venue, and comparing totals only, which would hide an order the app did not place until it fills. After an expected halt:

1. Wait until nothing the app did not place is left open.
2. Wait until a later run reports `reconciliation.last_result` as `clean` in `GET /operator/state`.
3. Re-arm.

`tests/test_reconciliation.py` pins this behaviour against Gemini and Coinbase account fixtures.

## The app's own fills and the venue's balance precision

A fill's notional, quantity × price, can carry more decimals than the venue reports a balance in. The ledger projected USD exactly and the reconciler compared for equality, so the app's own market order halted trading about four minutes after it filled (#118). The owner recorded this on the Gemini Sandbox, where each halt named only **balance, USD, available**; the BTC position, the fills, the order status and the USD hold all matched:

| Order | Quantity × price | Fee as displayed | Projected USD change | Sandbox change, 5 decimals |
| --- | --- | --- | --- | --- |
| Buy, 2026-10-05 12:00:13 UTC | 0.0001 × 85328.82 = 8.532882 | 0.03413 | -8.567012 | -8.56701 |
| Sell, 2026-10-06 10:45:19 UTC | 0.0001 × 85259.74 = 8.525974 | 0.0341 | +8.491874 | +8.49187 |

The rule that replaced it:

- A broker declares the unit it rounds an asset's balance to in `BrokerCapabilities.balance_increments`. Only the Gemini Sandbox declares one, `USD` at `0.00001`. A broker that declares nothing, which today means Coinbase and the simulator, is compared exactly, as before.
- `portfolio.ledger.apply_fills` settles every amount a fill moves in a declared asset, its quantity × price and its fee, in that unit: each is cut toward zero, fill by fill, before it is added. The projection is also checked unrounded, so a balance that is negative at full precision, or only as settled, still refuses. An undeclared asset, holds, positions, fills and order status are not rounded.
- The comparison is still equality. Both sides now have the venue's precision; no tolerance was added, so a difference of one cent, or of one unit of the declared precision, still halts. This keeps the decision in #43.
- The unit is declared by the adapter, never inferred from a reported value. A venue that prints a balance of 10000.00 as `10000` would otherwise look as if it reported whole dollars, and the cent difference that matters would be rounded away.

### Why fill by fill, toward zero

The first version of this rule rounded the projected balance once, half up. It fitted the two trades above, which left open whether the Sandbox rounds or truncates and whether it rounds each fill or the total. The sell of 2026-10-06 20:55 UTC answered both: it filled in two pieces, and the app halted on a USD gap of `0.00002`.

| Trade, 2026-10-06 UTC | Quantity × price | Fee | Sandbox USD after |
| --- | --- | --- | --- |
| Buy, 19:40 | 0.0001 × 84665.9 = 8.46659 | 0.03386 | 9991.42441 |
| Sell, 20:55, first piece | 0.000062 × 84390.47 = 5.23220914 | 0.02092 | |
| Sell, 20:55, second piece | 0.000038 × 84293.86 = 3.20316668 | 0.01281 | 9999.82604 |

The Sandbox credited 5.23220 and 3.20316, each piece cut to 5 decimals. Rounding the total once, half up, projected 9999.82606; cutting the total once projected 9999.82605. Against all four recorded trades, only cutting each fill toward zero matches every balance; rounding half up or half even, per fill or on the total, and rounding up each fail at least one. The sell side is proven by remainders of half a unit or more. The buy side is inferred: the one recorded buy with a remainder had `0.000002`, which every rule but rounding up agrees on. If a buy settles differently, it halts by one unit, and `drill.sh diagnose` shows the gap.

`tests/test_balance_precision.py` pins the recorded trades, the split sell, a partial fill, and the cases that must still halt.

## Filled orders with delayed fills

On 2026-10-07, Gemini Sandbox acknowledged an app sell as filled, but the immediate
`order/status` read returned 404. The execution store correctly kept the order
`pending_submit` with no fill. The next scheduled reconciliation skipped the
terminal order and halted on the missing fill and resulting exact balance and
position differences. The next trading cycle recovered the fill, and subsequent
reconciliations were clean (issue #137).

Before each comparison, the scheduler now refreshes every tracked open order and
every tracked filled order whose recorded fill quantities total less than the
venue-reported filled quantity. Recovery persists newly readable fills before the
ledger projects balances. A fully recorded filled order needs no refresh. When
an accepted or recovered order still lacks fills, execution logs a redacted
`order step=fill ... result=pending` line with filled and recorded quantities, and
its durable row stays pending. If fills remain unreadable at reconciliation,
the exact comparison still diverges, alerts, and halts. This rule does not add a
tolerance, skip a run, or change the settlement rule from #133.

The local tests replay the delayed read and the persistent lag, plus partial and
complete fill quantities and an adapter-level 404. Sandbox timing cannot be forced;
provider behavior remains unverified until a later natural lag event shows the
pending log line followed by a clean reconciliation.

## Failed pre-submit lookup on a new order

The execution engine saves each approved order before looking it up by
`client_order_id`. If that lookup fails during the same call that created the
saved row, the engine knows it has not called `submit_order`; the order was
never sent. It closes the row as `canceled` and writes the same
`order_closed_never_received` event used by the administrator close, with actor
`system`, the lookup failure as the reason, and the signal, strategy version,
and risk-decision links preserved. The operator receives one warning alert
through the configured destinations.

That cycle still reports a broker error. The kill switch stays unchanged, and
the next cycle creates a new signal and risk decision. The closed order cannot
be resubmitted. A row that existed when this call began remains unresolved and
follows recovery and the five-minute operator-review halt. If `submit_order`
itself fails or times out, the order remains `unknown` for recovery because the
venue may have received it. These paths have deterministic simulator coverage;
provider timing and alert delivery remain unverified until an owner-run
observation.

### Repeated lookup failures halt trading (#145)

Closing a never-sent order stops one slow lookup from halting trading, but it
would also let a status endpoint that stays down close an order on every signal
without end. The execution engine therefore counts never-sent closes in a row,
and a lookup that works, whether it finds the order or not, resets the count.
When the third close in a row happens, the trading loop halts through the
normal halt path, naming the count and the last failure type in the reason, and
sends the usual halt alert. All three orders are already closed, so nothing is
left pending; the operator re-arms after checking the venue. The count starts
over after the halt, so a re-arm gets a fresh allowance. A lookup failure on a
row that already existed, and a failure after `submit_order` starts, change
nothing in the count. The threshold is the constant
`NEVER_SENT_HALT_THRESHOLD` (3) in `app/trading.py`; it is not an environment
setting.

## Restart after the app's own fill (#147)

Startup recovery compares the broker with the last saved broker snapshot. The
scheduled reconciler saves a new snapshot every five minutes, so an own trade
filled and saved after the last snapshot is already in the broker's balances but
not in the snapshot. Before #147 recovery added only the fills of orders still
open, so a restart in that window read the trade as a divergence and halted at
startup. This happened on 2026-10-09 at about 00:19 UTC, after the app's own buy
at 00:15 UTC and before the next snapshot; the difference was exactly that fill.

Recovery now also reads every saved fill that happened after the snapshot was
recorded (`fills.occurred_at` after `portfolio_snapshots.recorded_at`), for any
order including finished ones, and projects them onto the snapshot with the same
per-fill settlement the scheduled reconciler uses (`apply_fills` with the
broker's balance increments). The comparison with the broker is still exact. A
difference those fills do not explain, a fill the broker does not show, or fills
that cannot be applied to the snapshot (a negative balance) still halt startup.
A fill already in the snapshot is not counted again because only later fills are
read. Own fills are saved under the trading lock that the reconciler also holds,
so none lands while a snapshot is being taken; a clock difference between the
venue's fill time and this host could only put a fill on the wrong side of the
boundary, which fails closed with a halt.

Fills that startup recovery itself saves for an ambiguous order are not
projected. That case still halts once for operator review, as the Phase 1 gate
documents. A missing baseline, a pending order the broker has no record of, an
unreadable store and an unavailable broker halt as before. Provider timing of a
real restart right after an own fill remains unverified until an owner-run
observation.

## A brief broker outage

On 2026-11-13 at 17:10 UTC the Gemini Sandbox answered the scheduled balance read with HTTP 503 "Maintenance". The reconciler halted trading on that one unreadable run. The venue answered again by the next run, reconciliation was clean, and nothing had been lost, but a halt needs an operator to re-arm it (#196).

A reconciliation that cannot read the broker compares nothing, so it is not evidence of a divergence. The scheduler now counts consecutive unreadable runs (`consecutive_unavailable_runs`, shown as **Unavailable in a row**):

- A failure that may clear by itself is *transient*: a timeout, a dropped connection, an open circuit, HTTP 429, or HTTP 5xx. The classification lives in `brokers/http.py` (`is_transient_provider_failure`) so `portfolio/` stays venue-neutral. A failure that does not say it is transient is not assumed to be.
- A transient run is logged, counted, and alerted (a warning that names the run and the limit) and does not halt trading. The `RECONCILE_HALT_AFTER_UNAVAILABLE`th run in a row halts it, with a critical alert. The default is 3: at the default interval the third run comes about ten minutes after the first.
- Any run that reads the broker resets the count, whether it is clean or diverged.
- A rejected credential or permission (401, 403), any other client error, and a response of an unexpected shape halt on the first run, as does a failure to persist the broker's snapshot. A divergence halts at once.
- The same rule covers the balance and position read, each tracked order's lookup, its fill read, and the open-order refresh before the comparison. It does not cover startup recovery, the execution engine's pre-submit lookup, or `UNKNOWN` order handling, which fail closed as before.
- A value of 1 reproduces the earlier behavior: the first unreadable run halts.

The count is held in memory, so a restart starts it at zero; startup recovery still halts when it cannot read the broker. While the broker is unreadable the trading cycle's own risk inputs report it unhealthy, so no new entry is opened even though the kill switch is still `RUNNING` (covered by `test_an_unreadable_broker_opens_no_entry_even_while_the_switch_still_runs`).

On 2026-12-05 the limit was reached for the first time. The Gemini Sandbox answered HTTP 503 to the scheduled balance reads at 20:53, 20:58 and 21:03 UTC, trading halted on the third, and the venue read normally again by 21:05. No order was pending and the balances matched the recorded fills exactly. Until #202 the Compose files did not pass `RECONCILE_HALT_AFTER_UNAVAILABLE` to the app, so the limit could not be changed on a Compose deployment; it was always 3.

The failed run sets the alert's severity, not the kill switch. Until #208 the alert looked only at the switch, so one HTTP 503 at 2026-12-07 17:48 UTC, two days into that halt, was sent as critical with "trading halted", although it was run 1 of 3 and halted nothing. A run that calls for a halt is critical; any other is a warning. If trading was halted before the run began, either one says "trading was already halted". The count of runs in a row still goes on while trading is halted.

A response of an unexpected shape is one the venue sent with a successful status. Until #210 the adapters reported several of these as an HTTP 502 of their own, which counted as transient, so for example Gemini balances that were not a list did not halt trading until the third run. They now raise `UnusableResponseError`, which is never transient. An HTTP 502 the venue itself sends still is.

### A reply to an order lookup that makes no sense (#212)

The same applies to a lookup of one order. Until #212 an HTTP 200 reply that was not an order, such as an empty body or a web page, could come back from an adapter as `None`, "the venue has no such order". The execution engine then sent the order (a second time, if the first had reached the venue), and the administrator's close accepted it as proof that the venue had never received the order. Now the adapter raises `UnusableResponseError`, and the answer is handled like any other failed lookup ([evidence and rule](phase-1.6-broker-adapters.md#an-order-lookup-that-makes-no-sense-212)):

- **A new order** is not sent. The engine closes it as never sent and warns, and three in a row halt trading (#143, #145).
- **A saved pending or unknown order** is not sent again and stays unresolved, so the trading loop's five-minute limit halts trading.
- **An administrator's close** is refused as a failed lookup and changes nothing.
- **Scheduled reconciliation** halts on the first run, as #210 set. On `main` before #212, a Gemini reply that was a web page or an error object became an invented order that replaced the tracked one, and the run came back clean.

Owner decision, 2026-12-08: such a reply counts as no answer (the order is not sent), not as an immediate halt of trading.

## Validation boundary

The automated suite uses only `SimulatedBroker`, deterministic fixtures, and temporary local state. No provider credentials, exchange writes, or live trading are used. The delayed-fill fix has adapter-level fixture coverage, but its real Sandbox timing remains owner-run verification when a natural lag event occurs. Other adapter and end-to-end evidence remains in Phase 1.6 and the Phase 1 gate.

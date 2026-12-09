# Phase 1.6 broker adapters

This card adds the provider-specific execution boundary after the risk,
execution, and reconciliation layer. `CoinbaseBroker` targets Coinbase
Advanced Trade, while `GeminiBroker` is permanently restricted to the Gemini
Sandbox host. Both implement the unchanged `BrokerInterface` and use `Decimal`
domain models.

## Safety and recovery contracts

- Coinbase private requests use a short-lived JWT. A 401 invalidates the
  cached token and permits one refresh; repeated authentication failure is
  returned to the caller.
- Gemini signs every private request with the Sandbox API key and HMAC secret.
  The adapter validates the configured URL at construction and rejects every
  host that does not end in `.sandbox.gemini.com`; the request base URL is then
  set to the internal Sandbox constant.
- Both adapters apply the shared token bucket, bounded 429 backoff, and
  circuit breaker before provider calls. The circuit health is exposed for the
  risk engine.
- A transport timeout during submission produces an `UNKNOWN` order attached
  to `AmbiguousSubmissionError`. A repeated submission first queries the
  persisted `client_order_id`; it does not blindly submit a second order.
- Coinbase native editing is limited to open limit orders whose replacement
  quantity is not below the filled quantity. Gemini advertises no native edit.
  Requests outside Coinbase's native bounds require a fresh `RiskApproval` and
  use cancel-and-replace.
- Authenticated Coinbase user-order events are supported, with bounded status
  polling available as the recovery path.
- An adapter whose venue settles a balance in a fixed unit declares the unit in
  `BrokerCapabilities.balance_increments`. Gemini declares `USD` at 5 decimals
  and Coinbase declares none, so only Gemini's fills are settled in that unit,
  one by one, before reconciliation ([why](phase-1.5-risk-execution-portfolio-reconciliation.md#the-apps-own-fills-and-the-venues-balance-precision)).

## Automated evidence

`tests/test_broker_adapters.py` runs the unchanged shared contract against both
adapters using `httpx.MockTransport`; it never contacts an exchange. The
fixtures cover:

| Capability | Evidence |
| --- | --- |
| Quote and authenticated request shape | Coinbase and Gemini contract tests |
| Submit, acknowledgement, fill, and duplicate idempotency | Shared contract tests |
| Ambiguous timeout and status-before-retry recovery | Coinbase timeout test |
| Gemini Sandbox host refusal | `test_gemini_rejects_every_non_sandbox_host` |
| Deterministic client order IDs and fill normalization | Shared contract tests and adapter mappers |

The automated suite is wire-contract evidence only. Owner-run verification is
still required before treating this as provider capability evidence: Gemini
Sandbox must exercise working, partial-fill, fill, cancel, reject, timeout,
and recovery states; Coinbase must perform read-only production reconciliation
with a view-only credential. No automated test places an order or contacts a
production exchange.

## Coinbase order search (#152)

Coinbase documents no lookup of an order by `client_order_id`, so the adapter
lists orders (`GET /orders/historical/batch`) and matches on `client_order_id`.
That search used to read up to ten pages of 250 orders, newest first, for every
new order, and reported "no such order" when the ten pages ran out with history
still unread.

**What Coinbase documents** (read on 2026-10-09 from the
[List Orders](https://docs.cdp.coinbase.com/api-reference/advanced-trade-api/rest-api/orders/list-orders)
and
[Create Order](https://docs.cdp.coinbase.com/api-reference/advanced-trade-api/rest-api/orders/create-order)
reference pages; no live call was made):

- `start_date` and `end_date` are RFC 3339 timestamps on an order's creation
  time: "The start date to fetch orders from (inclusive)" and "The end date to
  fetch orders from (exclusive)". Each response has `has_next` and a `cursor`.
- Create Order says that if a `client_order_id` "is not unique, the order will
  not be created" and the order with that ID "will be returned instead".

**What the pages do not say**, so the code does not rely on it: whether the date
filters apply to open orders, a maximum `limit` or a default page size, a
maximum number of orders or date range, the sort direction, how long or in what
scope a client order ID is remembered, the HTTP status of a duplicate, and what
`DUPLICATE_CLIENT_ORDER_ID` means.

**What the adapter does now**

- `ExecutionEngine` registers its order store with an adapter that offers
  `use_saved_orders`, so the search can read an order's saved creation time and
  product. A new order's pre-submit search starts five minutes before its
  creation time (a margin for clock difference) and names its product: one
  request. After a restart the search starts at the order's real saved creation
  time. An order with no saved record, or a store that cannot be read, gets the
  full listing, never a narrower one.
- The search returns "no such order" only when the listing reached its end and
  every page was a real page ([#212](#an-order-lookup-that-makes-no-sense-212)).
  If the ten-page budget runs out, or Coinbase reports more pages without a
  cursor, it raises `UnusableResponseError` and nothing is submitted. The
  engine then closes a new order as never sent (#143), so an unreadable search
  does not halt trading by itself.
- Duplicate protection at Coinbase is documented but its scope and retention are
  not, so the adapter does not depend on it to make a late submission safe.

Live behavior of the time filter is unverified until an owner-run read-only
List Orders request is recorded here.

## An order lookup that makes no sense (#212)

`ExecutionEngine.submit` sends an order when the venue says it has none, and the administrator's
close (`execution/closure.py`) closes a saved order on the same answer. Until #212 both adapters
also returned `None` ("no such order") for an HTTP 200 reply that said nothing of the kind: an
empty body, `null`, `{}`, a list of text, a web page, or `{"result": "error"}`. Through the real
engine and adapters that sent an order a second time and let a close through, for an order the
venue already held. `GeminiBroker` also read a web page or an error object as a `pending_submit`
order it had never been told about, and scheduled reconciliation then compared that invented order
with itself and came back clean. Both adapters also remembered the client order ID as the venue's
own when a reply named no order, so a later lookup asked by an ID the venue never issued.

**What counts now.** `get_order` returns `None` only for an answer that says the venue has no such
order, and returns an `Order` only for a reply that is an order. Anything else raises
`UnusableResponseError` (never transient, #210), so the engine does not send, the closer refuses,
and reconciliation halts on its first run.

| Venue and lookup | "No such order" (keeps working) | An order | Raises `UnusableResponseError` |
| --- | --- | --- | --- |
| Gemini `order/status`, by client order ID | HTTP 404; HTTP 200 with an empty list | A list with exactly one row carrying our `client_order_id`, an `order_id`, `executed_amount` and `is_live` or `is_cancelled` (others may sit beside it); a single object of that shape | Anything else: an empty body, `null`, `{}`, text, a web page, an error object, a list that holds rows but not ours, a row missing those fields or holding unusable values (see below), `trades` that is not a list |
| Gemini `order/status`, by venue order ID | HTTP 404 | One object of that shape with the `order_id` asked for | The same, and an object naming another order or client order ID |
| Coinbase Get Order | HTTP 404 | `{"order": {...}}` whose order has the `order_id` asked for and a `status` | The same kinds of reply, including a `NOT_FOUND` body sent with HTTP 200 and an order with a different `order_id` (except on the sandbox host, below) |
| Coinbase List Orders (the search) | A page with `orders` a list, `has_next` false, and no row of ours | The row with our `client_order_id`, if it has an `order_id` and a `status` | A page whose `orders` is not a list of orders or whose `has_next` is not a boolean, plus the cases in "Coinbase order search" |

**Values, not only keys (Gemini).** A row that has `executed_amount` and a state flag as keys is
still refused when their values cannot be used: `executed_amount` must be a finite, non-negative
number (a string or a JSON number, never `null`, text, `NaN`, a boolean or a list), `is_live` and
`is_cancelled` must be booleans, and `avg_execution_price` and `timestampms`, when sent, must read
as a price and as a time. Without this, `executed_amount: null` read as an order with nothing
filled, and text in that field crashed the adapter with an error that was not a `ProviderError`, so
the engine and the closer did not treat it as a failed lookup.

**Another order's reply (Coinbase).** A Get Order reply whose `order_id` differs from the one asked
for is refused. Taking it would have built an order from another order's state and replaced the
remembered venue ID, so later fills and cancels would have targeted the other order. The sandbox
host `api-sandbox.coinbase.com` is the one exception, because it answers with fixed sample orders
whatever ID is asked for; the adapter recognises it by the exact host of its base URL.

The same check covers the pages the Coinbase account and fills reads share. Their key (`accounts`
or `fills`) must be a list; a page without it used to read as an empty account or no fills, which
for fills is the second half of the proof a close needs.

**Evidence.**

- **Gemini HTTP 404** for an order the venue never saw: seen in the production paper log on
  2026-10-06 and 2026-10-08 (#119, #143). Gemini's Get Order Status page (read 2026-12-08) lists
  404 among the answers and the state fields above, and says nothing of the by-client-ID list or of
  what a 404 contains.
- **Gemini empty list:** accepted since #35 as the answer when nothing matches; never recorded from
  the Sandbox. **A list that holds only other orders** was read as "no such order" until #212. No
  recorded reply has it, and a list of someone else's orders does not show that the venue has none
  of ours, so the owner chose on 2026-12-08 to treat it as unusable. If the Sandbox ever answered
  an unknown client order ID that way, new orders would be closed as never sent and three in a row
  would halt trading.
- **Coinbase:** List Orders documents `orders` and `has_next` as required (read 2026-12-08), and
  the captured sandbox replies (2026-09-24) write empty lists as `[]`. Get Order's 404 body is
  fixtured from the documentation (`tests/fixtures/coinbase/error_not_found.json`), not captured.
  The adapter compares a Get Order reply's `order_id` with the one asked for everywhere except the
  sandbox host, because Coinbase's sandbox answers with its own fixed sample orders.
- **Not recorded anywhere:** the body of a 404 from either venue. Both adapters read an HTTP 404 by
  its status alone, so a 404 from something in front of the exchange would still be read as "no such
  order". That is not changed here.

**Out of scope.** Cancel and edit replies, Coinbase products and candles, what the adapters do with
an unusable reply to *sending* an order (it is still saved as `pending_submit`, and the next lookup
resolves it), and a fill row that leaves out its size or price.

**Evidence status:** automated only (`tests/test_garbled_order_lookup.py`, over `httpx.MockTransport`).
No exchange was contacted, and a reply like these cannot be forced from the Sandbox.

## ETH-USD Sandbox probe (#171)

`probes/gemini_sandbox_lifecycle.py` now takes `--symbol` with exactly two
choices, `BTC-USD` (the default, unchanged) and `ETH-USD`. Each symbol has a
profile of order sizes (`ETH-USD`: 0.01 probe, 0.0001 undersized, 0.2 partial
cap), and every URL is built from `_gemini_symbol`. Any other symbol is refused
before a request is made. Two steps are new for both symbols:

- `symbol_details` reads the public Get Symbol Details through the adapter's
  `get_symbol_rules` and compares the smallest order, quantity step, and price
  step with the values the check assumes. For ETH-USD those assumptions are
  Gemini's published 0.001 and 0.000001, not yet seen on the Sandbox.
- `balance_precision` projects the base-asset and US dollar balances after the
  capped order with `apply_fills` and the adapter's declared balance units (the
  rule the paper app reconciles with), reads the Sandbox's balances, and
  records the decimals it writes for each asset and the broker-minus-projected
  differences. No balance is recorded.

The run begins with a typed confirmation that the key is not for the account
the paper app trades on, and cancels any resting order in `finally` as before.

**Evidence status:** automated only. The tests in `tests/test_probes.py` drive
the probe against a fake Sandbox, so they show the probe's behavior, not
Gemini's. Gemini's ETH-USD limits, whether an ETH order round trip reconciles
at difference 0, and how the Sandbox rounds ETH and US dollar balances are
**unverified** until the owner runs the probe on a second Sandbox account and
the dated, redacted result is recorded here and in
[owner-run-exchange-checks.md](owner-run-exchange-checks.md). Until then, no ETH
claim in these docs rests on a mock, and a second symbol must not be deployed
(#170).

| Date | Commit | Result |
| --- | --- | --- |
| _not yet run_ | | Owner-run, second Sandbox account: `python -m probes.gemini_sandbox_lifecycle --symbol ETH-USD` |

## Phase 1 gate corrections

The [Phase 1 gate](phase-1-gate-acceptance.md) checked both adapters against
the providers' documentation on 2026-09-24 and corrected their wire formats:

- **Coinbase:**
  - reads every page of accounts;
  - uses the documented historical order and fill endpoints, and searches
    List Orders for a timed-out order;
  - builds per-request JWTs with the full path, `kid`, and `nonce`;
  - sends `side` on create and reads the order back for its fill state;
  - treats failed cancels and edits as failures;
  - checks key permissions for live mode.
- **Gemini:** requests `include_trades` and reads `trades` and `fee_amount`.

## Local validation

The repository preflight remains the required CI gate: Ruff format, Ruff lint,
mypy, and pytest with an 80% coverage floor. Provider credentials are not read
by the test suite.

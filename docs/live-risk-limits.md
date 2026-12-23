# Live risk limits

Live mode starts only when every limit below is set and positive (#222). There are no defaults
for them in `live`; a missing, zero, negative or unreadable value refuses the start and names the
setting. The meaning of each is in the [configuration reference](user-manual.md#configuration-reference).

Setting these does not enable live trading. #13 and a separate owner decision do that. The live
trading loop (#223) stays off until `LIVE_RUNTIME_ENABLED=1`.

## Approved starting values

None approved yet. The owner chooses them, and the values and date are recorded here before #13
enables any order path.

| Setting | Approved value | Date |
| --- | --- | --- |
| `LIVE_MAX_TRADE_NOTIONAL` | | |
| `LIVE_MAX_SYMBOL_POSITIONS` | | |
| `LIVE_MAX_AGGREGATE_ALLOCATION` | | |
| `LIVE_MIN_CASH_RESERVE` | | |
| `LIVE_MAX_DAILY_LOSS` | | |
| `LIVE_MAX_DRAWDOWN` | | |
| `LIVE_ORDER_QUANTITIES` | | |

The limit on the number of open positions (5) and the quote, volatility, price-divergence and
slippage gates keep their built-in values.

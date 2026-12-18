# Dedicated BTC execution for Elisabeth

This optional API accepts a single BTC perpetual strategy on its own cross-margin subaccount. It is disabled by default. Existing TradingView clients keep using `/webhook`. The two interfaces use different authentication secrets.

## Local preview

The Elisabeth checkout includes `research/hypertrade_preview.py`. From that checkout, pass this checkout's directory as `--server` and an interpreter with this project's dependencies as `--python`.

```bash
python3 -B research/hypertrade_preview.py --server /path/to/hypertrade2 --python python3.11 --demo
```

The helper binds a temporary loopback port, starts this ASGI app in a clean working directory with a one-time token and validates historical commands. Its wallet value is deliberately invalid. No signing, account access or database is involved. Use the SDK version pinned in `pyproject.toml`.

## Server settings

Use a separate instance and persistent local database for an account dedicated to the engine. Configure the normal HyperTrade settings for the intended network. Keep the listener private, restrict source IPs, and keep the TradingView webhook inaccessible to other strategies on that account. The BTC routes require the dedicated Bearer token even when IP filtering is enabled.

| Setting | Meaning |
|---|---|
| `HYPERTRADE_BTC_EXECUTION` | `off` by default. `preview` requires `HYPERTRADE_DRY_RUN=true`. `test` and `prod` require a matching `HYPERTRADE_ENVIRONMENT` and dry-run disabled. |
| `HYPERTRADE_BTC_TOKEN` | A random secret of at least 32 printable ASCII characters without spaces, distinct from the TradingView secret. Only this token is shared with the engine. |
| `HYPERTRADE_BTC_MAX_NOTIONAL_USD` | Required for orders, default zero. Set an absolute cap on entry notional in USD. |
| `HYPERTRADE_BTC_MAX_LEVERAGE` | Integer from 1 to 10, default 3. The BTC API rejects requested leverage above 10×, including in preview. Lower configured limits and the venue maximum also apply to new entries. |
| `HYPERTRADE_BTC_MAX_RISK_PCT` | Estimated loss ceiling in percent of account value, default 1. Uses 5.14% of estimated notional. Gaps and execution costs can exceed this estimate. |
| `HYPERTRADE_SUBACCOUNT_ADDR` | Required for network execution. The master account is never a fallback for these routes. |
| `HYPERTRADE_DB_PATH` | Persistent SQLite database shared by local workers. Both database and idempotency must be enabled for orders. |

The default token for the existing webhook cannot unlock these routes. Use one instance per trading account and an API wallet dedicated to that instance. File locks coordinate workers using the same local database. Running independent copies with different databases for the same wallet is unsafe.

## API

Both routes use JSON POST with `Authorization: Bearer <BTC token>`. The payload includes the expected mode, `issued` in current Unix seconds and `trade` as the UTC confirmation hour in Unix seconds. The client must use synchronized time. A mode mismatch or stale request fails closed.

- `/v1/btc/state` reads the subaccount and the BTC book. With `trade=0` it expects a flat account. An existing order or position must match the strategy's client order IDs. In preview this route returns capabilities only.
- `/v1/btc/order` accepts `enter`, `partial`, `stop`, `close` and `emergency`. The caller includes the account identifier returned by the state route, the position side, quantity in BTC, expected absolute position size, price limit or stop trigger and leverage. Unexpected fields are rejected. Preview returns the mapped SDK order arguments without checking an actual account or simulating fills.

An entry uses an IOC limit grouped with a native 5% reduce-only stop. This prevents a resting entry from outliving the local signal. An IOC can miss or fill only partly. [Hyperliquid may cancel the child stop after a partially filled parent](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/take-profit-and-stop-loss-orders-tp-sl). The executor checks the resulting subaccount and attempts a reduce-only emergency exit if a known fill lacks protection. The exit itself can fail. The client monitors profit targets and requests stop updates. Keep the client running to manage the position.

Order IDs are deterministic. The server persists reservations before submitting to the venue and serializes commands across local processes. On ambiguous outcomes inspect the subaccount and the outstanding client order ID. Never reset the database or submit a fresh identifier to bypass an unresolved order. The server checks the residual position after reductions and only removes a verified owned stop from a flat account.

## Tests

`python3.11 -B -m pytest tests/test_btc_execution.py` exercises authentication, limits, retries, stale state, SDK wire encoding, partial fills and reduce-only exits. The cross-repository test in Elisabeth uses a local venue double. These tests do not establish that signed orders have been accepted on either network.

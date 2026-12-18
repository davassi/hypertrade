# HyperTrade for eToro Demo

A private HTTP service for bots. Run it independently of the Hyperliquid daemon.
It does not load TradingView routes, Hyperliquid settings or the checkout's
`.env`. The two services can run on the same host with different ports and databases.

The service accepts long market orders, partial reductions and explicit full
closes. Unit orders use 1×. Demo also accepts USD orders at 1× and, when enabled,
2× CFDs. Every new eToro Demo CFD gets a fixed stop. The service has no
live-account execution path.

## Run offline

Install the package from the repository root in a virtual environment using
Python 3.10 or later. These shell examples use Bash.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
export HYPERTRADE_ETORO_MODE=paper
export HYPERTRADE_ETORO_TOKENS="$(python -c 'import json,secrets; print(json.dumps({"alpha": secrets.token_hex(32)}))')"
python -m hypertrade.etoro &
server_pid=$!
```

The service listens on `127.0.0.1:6490`. Keep it local. Give each bot only its
own token. Persist tokens in a secret store for later sessions. For the first
local check, continue in the same shell so the token is still set.

```bash
base=http://127.0.0.1:6490
token="$(python -c 'import json,os; print(json.loads(os.environ["HYPERTRADE_ETORO_TOKENS"])["alpha"])')"
bot_request() {
    printf 'Authorization: Bearer %s\n' "$token" | curl -fsS -H @- -H 'Content-Type: application/json' "$@" || return
    printf '\n'
}
curl --retry 5 --retry-connrefused -fsS "$base/health"
bot_request "$base/ready"
```

Verify that `mode` is `paper`. The following example uses a fresh paper ledger.
It opens 10 simulated units, sells 3, then closes the remaining 7. Use the
`position_ids` returned by the opening command. A paper position has a synthetic
ID, no broker order ID and no market price.

```bash
entry=$(bot_request "$base/v1/orders" -d '{
  "command_id":"alpha-001", "strategy_id":"alpha", "action":"open",
  "symbol":"AAPL", "product":"real", "side":"long", "units":"10"
}')
printf '%s\n' "$entry"
pid=$(printf '%s' "$entry" | python -c 'import json,sys; print(json.load(sys.stdin)["position_ids"][0])')
bot_request "$base/v1/orders" -d '{
  "command_id":"alpha-002", "strategy_id":"alpha", "action":"reduce",
  "position_id":'"$pid"', "units":"3"
}'
bot_request "$base/v1/orders/alpha-002"
bot_request "$base/v1/positions"
bot_request "$base/v1/orders" -d '{
  "command_id":"alpha-003", "strategy_id":"alpha", "action":"close",
  "position_id":'"$pid"'
}'
bot_request "$base/v1/positions"
kill "$server_pid"
wait "$server_pid" || true
```

Replaying the same IDs returns the saved results. Generate new IDs for an
intentionally new cycle. Paper mode simulates immediate fills locally and
does not check eToro instrument eligibility or market prices.

## Connect a virtual account

Generate an [eToro Demo key](https://api-portal.etoro.com/core/getting-started/authentication)
with read permission first. Inject the application key and Demo user key
into the service environment using a secret manager. Keep them out of source
control, bot commands and logs.

All variables below begin with `HYPERTRADE_ETORO_`.

| Suffix | Behavior |
| --- | --- |
| `MODE` | `paper` by default, `read_only` to inspect Demo or `demo` to enable virtual trades. Other modes fail startup. |
| `TOKENS` | Required JSON object mapping strategy IDs to distinct bearer tokens. Each token must have 32 or more printable ASCII characters without spaces. |
| `API_KEY`, `USER_KEY` | Both required in `read_only` and `demo`. Use a Demo user key with write permission for virtual execution. |
| `DB_PATH` | A dedicated persistent SQLite file. Defaults to `hypertrade_etoro_paper.db` or `hypertrade_etoro_demo.db` in the working directory. Use an absolute path for deployment. |
| `ENTRIES_ENABLED` | Defaults to true. Set false and restart to block new entries while keeping exits available. |
| `ALLOW_2X` | Defaults to false. Enable only for new 2× Demo CFD orders. Turning it off leaves reductions and closes available. |
| `PORT` | Defaults to 6490. The module entry point binds to IPv4 loopback only. |

Run one instance and one ledger per account. The application binds the ledger
to the [authenticated Demo CID](https://api-portal.etoro.com/api-reference/identity/get-authenticated-user-profile)
on first authenticated use. If the profile endpoint returns HTTP 403, the
service obtains the CID from the authenticated [Demo portfolio snapshot](https://api-portal.etoro.com/api-reference/trading--demo/get-aggregated-portfolio-snapshot).
Both paths require a positive integer CID matching any existing binding.
The same account can rotate keys and switch
between read-only and Demo modes without losing position ownership.
Do not start a second independent ledger for the same account.

1. Start with `HYPERTRADE_ETORO_MODE=read_only python -m hypertrade.etoro`.
   Inspect `/ready`, `/v1/account` and `/v1/instruments?symbol=AAPL` using the
   local bearer token. Check the counts against the [Demo portfolio](https://api-portal.etoro.com/api-reference/trading--demo/get-demo-portfolio-breakdown).
2. When ready for virtual orders, restart with the Demo write key, the same
   ledger path and `HYPERTRADE_ETORO_MODE=demo`. Verify the returned mode.
   Confirm the requested product and unit precision are permitted.
3. For each new command, wait for a confirmed execution and verify positions
   before proceeding to the next command. Use the returned eToro position ID.
   Never substitute a symbol, a paper ID or the first position in the portfolio.

In the order body `product` identifies the requested settlement type. **`real`
means the underlying asset in the virtual portfolio** and `cfd` requests a CFD.
Neither value changes the environment. The service checks [instrument eligibility](https://api-portal.etoro.com/api-reference/trading--demo/check-instrument-trading-eligibility)
and requires an exact symbol match. Price-dependent minimum exposure, market
availability and available funds remain subject to eToro's execution checks.

## USD orders and fixed stops

For a Demo open, supply exactly one of `units` or `amount_usd`. USD orders
use up to two decimal places. Paper mode only simulates units.
Check `long_usd` on `GET /v1/instruments?symbol=ETH` for eligible products,
leverage, minimum amounts and any broker-provided stop limits. The local
`ALLOW_2X` switch applies separately.

HyperTrade sets the stop for new eToro Demo CFDs at **50% of initial margin**
or the lower broker maximum. This rule covers both USD and unit orders. It
leaves underlying assets, offline paper trades and Hyperliquid unchanged.
For a long CFD the price distance equals the margin percentage divided by
leverage. At a hypothetical ask of 1,600 USD, a 2× long with 1,000 USD of
margin would have a stop at 1,200 USD. An exit at that price would lose
about 500 USD before costs and slippage.

```json
{
  "command_id": "alpha-eth-001", "strategy_id": "alpha", "action": "open",
  "symbol": "ETH", "product": "cfd", "side": "long", "leverage": 2,
  "amount_usd": "1000"
}
```

For [Demo execution](https://api-portal.etoro.com/api-reference/trading--demo/submit-an-order-for-asynchronous-processing),
`amount_usd` specifies invested margin. Omit `stop_loss_rate` to use the
default or give a tighter absolute price within the broker's limits.
HyperTrade rejects wider stops, missing limits and stale or invalid quotes.
It uses the latest [eToro ask](https://api-portal.etoro.com/api-reference/market-data/get-instrument-market-rates)
and rounds the computed long stop up. The actual fill may differ from the
quote. eToro checks the permitted level at execution. Neither the stop
price nor the realized loss is guaranteed. The order receipt records the requested
stop and amount. `requested_units` is null for USD orders. Read `filled_units`
and `avg_price` from the confirmed execution. Check `GET /v1/positions`
for current leverage and the broker's current `stop_loss_rate`. A null
rate means no active level was confirmed. The portfolio can lag an execution
by several seconds. Refresh the read before drawing conclusions about an
absent position. Never repeat the open with a new command ID to verify it.

### Applying the margin stop to an open Demo CFD

Use the position ID and current fixed stop from `GET /v1/positions`. The
following example uses a hypothetical position with a tighter existing stop.
This explicit command can increase the distance to the stop.

```json
{
  "command_id": "alpha-stop-001", "strategy_id": "alpha",
  "action": "set_margin_stop", "position_id": 9001,
  "expected_stop_loss_rate": "1400"
}
```

The service checks ownership, units, the observed stop, pending closes and edit
permissions. It calculates the replacement from the actual entry price and
the smaller of the original and remaining booked margins, capped at the
unadjusted margin implied by leverage. Only positions with a 1:1 opening
conversion are supported for edits. The [eToro Demo edit](https://api-portal.etoro.com/api-reference/trading--demo/modify-stop-loss-and-take-profit-settings-on-an-open-position)
sets only the fixed stop and preserves the take profit. A matching existing
stop needs no broker write.

An accepted edit carries an `operation_id`. Poll the original command until
`stop_confirmed` indicates that the portfolio showed the requested rate.
A full exit can proceed during a pending edit. Its confirmed execution marks
the outstanding edit `superseded`. Polls never resubmit a stop change.

## Local API

Every endpoint except `GET /health` requires `Authorization: Bearer <strategy-token>`.
POST requests require JSON, a Content-Length header and a body of at most 8 KiB.
Quantities use decimal strings in responses. Send up to 15 digits including
at most 10 decimal places for units and prices. Additional fields, leverage above 2×, shorts and
implicit reversals are rejected.

| Method and path | Result |
| --- | --- |
| `GET /health` | Process liveness without broker access. |
| `GET /ready` | Current mode and entry switch. Network modes verify Demo access. |
| `GET /v1/account` | Counts of direct positions and pending orders, including unmanaged activity on Demo. |
| `GET /v1/instruments?symbol=AAPL` | Eligible long products for units and USD, sizing limits and exit permissions. Requires a network mode. |
| `POST /v1/orders` | One explicit `open`, `set_margin_stop`, `reduce` or `close` command. |
| `GET /v1/orders` | Stored unresolved commands for the authenticated strategy, including after a restart. |
| `GET /v1/orders/{command_id}` | Refresh one unresolved order. Terminal results come from SQLite. |
| `POST /v1/orders/{command_id}/verify-close` | Check a candidate close order ID against eToro with a read-only lookup. |
| `GET /v1/positions` | Managed positions for the authenticated strategy, checked against the Demo portfolio in network modes. |

Choose a unique `command_id` for each intent across the account. IDs can
contain letters, digits, dots, underscores, colons and hyphens, beginning
with a letter or digit, up to 96 characters. Reuse the same ID and fields
on a transport retry. A reused ID with different parameters yields HTTP 409.

The service records an execution UUID before sending an order. HTTP 202 from
the local POST means the result is unresolved. HTTP 200 on POST can include a
terminal rejection. Inspect `status`, `terminal`, `filled_units`, `avg_price`
and `position_ids`. Poll the individual GET until terminal, respecting
`Retry-After` and the [shared eToro rate limits](https://api-portal.etoro.com/core/getting-started/rate-limits).
The service makes one status check per poll, with no background trading or retries.
For a Demo open, `order_id` identifies the overall order. The
`opening_order_ids` map records the opening order of each position. The
portfolio check matches these IDs and `opening_order_type_id` before an exit.

- `pending`, `waiting_for_market`, `partial` and `pending_cancel` can still change.
- `filled`, `filled_partial`, `rejected`, `cancelled`, `expired`, `cancelled_partial`
  and `rejected_partial` are terminal. A best-effort order that finishes below
  the requested quantity returns `filled_partial`. Always use actual executed units.
- `unknown` keeps the original UUID reserved. For [Demo v3 opens](https://api-portal.etoro.com/api-reference/trading--demo/submit-an-order-for-asynchronous-processing),
  [order lookup](https://api-portal.etoro.com/api-reference/trading--demo/get-order-information-and-position-details)
  can use the UUID even after a lost response.
- For a [reduction or full close](https://api-portal.etoro.com/api-reference/trading--demo/close-demo-position-by-units),
  the service checks the [closing order](https://api-portal.etoro.com/api-reference/trading--demo/get-close-order-information-and-closed-position-details)
  by its separate ID. If this ID is lost, `review_required` reports the latest
  observed units and any pending close when available. Inspect the Demo account.
  A balance change cannot prove which order executed. The lock remains in place
  while the outcome is uncertain. Do not delete the ledger or send a replacement ID.

If you find the missing close order ID in eToro, send `{"order_id":502}`
(using the actual numeric ID) to `POST /v1/orders/{command_id}/verify-close`.
This performs a broker GET, including in `read_only` mode. It can attach a
previously unknown ID only when eToro returns the original UUID in
`referenceID` and the account, instrument and execution details agree.
This field is optional at eToro. If absent or mismatched, the response is
HTTP 409 and the command stays unresolved. There is no forced reset.

An unresolved order blocks other commands for the same strategy and instrument,
except for a full close during a pending stop edit.
An exit requires an owned position with matching account, product, instrument,
direction, opening order, leverage and balance. A reduction must leave a positive
balance. A full close must omit `units`. Manual and copied positions never become
managed simply because they share the symbol.

## Regression tests

```bash
python -m pip install -r requirements.txt
python -m pytest tests/etoro
python -m pytest
```

Tests use temporary databases, local tokens and an HTTP transport double.
One test starts and restarts the paper server on temporary loopback ports.
The tests require no broker credentials or trading network. They exercise wire
formats, account isolation, permissions, partial fills, throttling, restarts,
concurrent delivery and lost responses. A passing run does not establish
that your particular eToro Demo account accepts a given trade.

# Tech Debt Register

Living list of known structural / maintainability / correctness debt in HyperTrade.

**Scope rule:** this service stays a *thin executor*. Items that would add
trading / position / risk logic (sizing, balance caps, stop-loss, …) belong to
the strategy bot and are intentionally absent here.

**Severity:** `P0` correctness on the money path under load · `P1` should fix ·
`P2` cleanup / hygiene.

Entries are point-in-time observations — verify file references against current
code before acting.

---

## Open

### Concurrency / scale

- **[TD-3] Rate limiter is per-process** (`P1`) —
  `middleware/rate_limit.py` keeps counters in an in-process dict, so
  `uvicorn --workers N` multiplies the effective limit by N; the per-IP dict
  also never evicts (unbounded memory). The design is single-process.
  *Fix:* document/enforce a single worker and bound/evict the dict. **Not** Redis.

### Error handling

- **[TD-16] Schema-validation 422 hides the offending field** (`P2`) —
  `routes/webhooks.py::_validate_schema` catches `JSONSchemaValidationError` and
  re-raises `HTTPException(422, detail="JSON schema validation error")`,
  discarding the underlying field path and constraint — and it does not log them
  either, so neither the response nor the server log says *what* failed. An
  integrator gets an opaque 422 and must re-run the validator offline to find the
  cause (observed: a 780-payload basket that all 422'd solely on
  `general.secret` `minLength:1`, an empty-string secret that the sender should
  have omitted). *Fix:* surface the failing **field path + constraint** only —
  e.g. `"/".join(map(str, exc.absolute_path))` + `exc.validator` — in `detail`
  and/or a WARNING log.
  **Do not** echo `exc.message` or the instance value: schema errors quote the
  offending value, and `general.secret` is a credential (would leak the secret
  on a length/format mismatch).

### Security / hygiene

- **[TD-8] `trusted_hosts` defaults to `["*"]`** (`P2`) —
  with `enable_trusted_hosts=true` the TrustedHostMiddleware allows every
  `Host`: a guard that looks enabled but is wide open. *Fix:* a validator that
  errors/warns on `["*"]` while the feature is enabled.

- **[TD-9] Webhook secret travels in the JSON body** (`P2`, note-only) —
  `general.secret` (vs the `Authorization: Bearer` header used by `/history`).
  Dictated by TradingView's webhook format (no custom headers); the comparison
  is already timing-safe (`hmac.compare_digest`). Accepted; revisit only if a
  header path becomes possible.

### Maintainability

- **[TD-10] `routes/webhooks.py` is 751 lines** (`P2`) —
  mixes the webhook handler + helpers with 4 read-only history endpoints
  (`history_router`, which has its own auth dependency). Clean seam: extract
  `history_router` into `routes/history.py` (~130 lines, near-zero coupling).
  Don't split further — the rest is cohesive.

- **[TD-11] Setup wizard never sets `trust_forwarded_for`** (`P2`) —
  `setup.py` collects the IP whitelist but not
  `HYPERTRADE_TRUST_FORWARDED_FOR`; behind a reverse proxy that silently 403s
  every whitelisted client. *Fix:* prompt for the proxy case, or document it in
  the wizard output.

- **[TD-12] `api_url` re-validates an already-validated field** (`P2`, trivial) —
  the `config.py` property has an unreachable `else: raise` (the field validator
  already guarantees `prod`/`test`). *Fix:* simplify to a dict lookup.

- **[TD-19] `cancel_or_reverse` on a FILLED order CLOSES the position** (`P2` today,
  `P0` the day it gets a caller) — `routes/hyperliquid_execution_client.py:215`.
  The name reads like a cancel; on `OrderStatus.FILLED` it calls `close_position`,
  which sends a real reduce-only market order. **It currently has zero callers** —
  it is a loaded gun, not a live bug. Surfaced 2026-08-12 by the maker-entry
  execution review; that study CLOSED on 2026-08-27
  (`cointegration-quantdesk/docs/MAKER-ENTRY-FINDINGS.md`), so the note would
  otherwise die with the archived spec. *Fix:* split into `cancel()` and
  `reverse()` and let the caller choose, or delete it until something needs it.

- **[TD-20] `OrderRequest.post_only` is a dead field** (`P2`) —
  declared on `OrderRequest` (`routes/hyperliquid_service.py:44`) and on
  `OrderResult` (`:68`), set exactly once (`routes/webhooks.py:287`, hard-coded
  `False`), and **never read by the execution client nor passed to the exchange**.
  Setting it `True` would silently still send a taker IOC. *Fix:* either wire it
  (ALO order type) or drop both fields. Same origin as TD-19; the maker-entry
  CLOSE makes "wire it" the less likely branch, which is exactly why the field
  should not sit there looking usable.

- **[TD-21] `_normalize_price` takes `is_buy` and ignores it** (`P2`, trivial) —
  `routes/hyperliquid_execution_client.py:346`. The signature promises
  direction-aware rounding; the body rounds to nearest on the HL price grid and
  never references `is_buy` (both call sites, `:112` and `:157`, pass it). The
  in-code comment explains why it is safe — the aggressive premium is applied
  upstream, so nearest-rounding still crosses for an IOC — but a reader trusting
  the signature would assume buys round up and sells round down, and they do not.
  *Fix:* drop the parameter, or honour it. Do not "fix" it by rounding
  directionally without re-checking the premium logic.

### Tests / toolchain

- **[TD-14] Suite is env-sensitive and pytest runs only on python3.11** (`P2`) —
  the repo's `python3` is 3.14 (no pytest); some flows still depend on ambient
  `HYPERTRADE_*`. A real CI gap. *Fix:* a conftest/fixture that sets baseline env,
  and a pinned/tested interpreter. (Partly mitigated by TD-13's hermetic fixtures.)

- **[TD-15] Idempotency can't be load-tested in isolation** (`P2`, testability) —
  dry-run returns *before* `reserve()`, so the nonce/dedup path can't be stressed
  without hitting the exchange. *Fix:* a test-only "mock execution" seam,
  if/when needed.

---

## Resolved

- 2026-06-28 `0fbd9f4` — **TD-18**: the invalid-JSON debug log now redacts the
  webhook secret. `routes/webhooks.py::_log_invalid_json_body` passes the raw body
  through `_redact_secrets` (masks any `"secret": "…"` field via pattern + the
  configured secret value verbatim), so a malformed payload can no longer leak
  `general.secret` at WARNING level. Covered by
  `test_invalid_json_body_log_redacts_secret`.
- 2026-06-22 `25cf438` — **TD-2**: domain errors mapped into the taxonomy —
  unknown symbol → `HyperliquidValidationError` (400), malformed exchange
  response → `HyperliquidAPIError` (502); no more raw 500s on the order path.
- 2026-06-22 `d01076b` — **Telegram feature removed** (unused): deleted the
  notification path + the `/admin/telegram` runtime-reconfig endpoint and dropped
  the `pyTelegramBotAPI` dependency. Moots **TD-5** (narrow Telegram exception
  handling) and **TD-7** (`telegram_bot_token` as `SecretStr`).
- 2026-06-22 `5995bac` — **TD-17**: dropped `close_position`'s nested
  premium-escalation retry (it conflicted with cloid idempotency, and
  slippage-escalation policy belongs to the strategy bot). Single reduce-only
  IOC now.
- 2026-06-22 `2c27b08` — **TD-1**: deterministic cloid (from nonce) +
  query-before-resubmit prevents double-submitting an order on retry.
- 2026-06-22 `8405351` — **TD-6**: per-order meta fetch memoized (5 → 1
  `metaAndAssetCtxs` POSTs), dead balance fetch dropped.
- 2026-06-22 `5ef2dc9` — **TD-4**: completed nonces swept by age, bounding the
  `idempotency_keys` table.
- 2026-06-22 `6786201` — **TD-13**: webhook/health test fixtures made hermetic;
  `master` is green regardless of ambient env.
- 2026-06-22 `a8facf4` — **P0 #1**: raw `requests` transport errors translated
  into the retry taxonomy (the dead network-retry branch is now reachable).
- 2026-06-22 `e3f57e1` — **P0 #2**: SQLite `busy_timeout` + WAL via a shared
  connection factory (concurrent "database is locked" under threaded order
  placement).
- 2026-06-22 `0c3a49c` — dead config fields & code removed, false "mock mode"
  docstring corrected, dead `default_premium_bps=5.0` dropped, app version
  single-sourced from `version.py`.

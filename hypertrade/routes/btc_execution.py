"""Opt-in BTC perpetual execution for a single dedicated cross-margin subaccount.

The client owns signals and timing. This API owns credentials, venue verification,
order IDs and the final exposure check. The TradingView path remains independent.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import logging
import time
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from hyperliquid.utils.types import Cloid
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import BTC_LEVERAGE_LIMIT
from ..idempotency import ReserveOutcome
from ..security import require_ip_whitelisted
from .hyperliquid_data_client import HyperliquidDataClient
from .hyperliquid_execution_client import HyperliquidExecutionClient

log = logging.getLogger("uvicorn.error")
HOUR = 3600
COIN = "BTC"


def authorize(request: Request):
    settings = request.app.state.settings
    if settings.btc_execution == "off" or not settings.btc_token:
        raise HTTPException(403, "BTC execution disabled")
    expected = "Bearer " + settings.btc_token.get_secret_value()
    if not hmac.compare_digest(
        request.headers.get("authorization", "").encode(), expected.encode()
    ):
        raise HTTPException(401, "BTC authentication required")


router = APIRouter(
    prefix="/v1/btc",
    tags=["BTC execution"],
    dependencies=[Depends(require_ip_whitelisted()), Depends(authorize)],
)

Amount = Annotated[D, Field(gt=0, max_digits=14, decimal_places=5, allow_inf_nan=False)]


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["preview", "test", "prod"]
    trade: int = Field(strict=True, ge=0, multiple_of=HOUR)  # UTC confirmation close
    issued: int = Field(strict=True, gt=0)


class Command(Query):
    action: Literal["enter", "partial", "stop", "close", "emergency"]
    side: Literal["long", "short"]
    quantity: Amount
    expected: D = Field(ge=0, max_digits=14, decimal_places=5, allow_inf_nan=False)
    price: Amount
    leverage: int = Field(strict=True, ge=1, le=BTC_LEVERAGE_LIMIT)
    account: str = Field(pattern=r"^(preview|[0-9a-f]{24})$")

    @model_validator(mode="after")
    def check_shape(self):
        if not self.trade or self.price != grid(self.price, False):
            raise ValueError("Invalid signal time or BTC price tick")
        if self.action == "enter":
            if self.expected or self.quantity * self.price < 10:
                raise ValueError("Invalid entry size")
        elif self.action == "partial":
            if not self.quantity < self.expected:
                raise ValueError("Partial must leave a position")
        elif self.quantity != self.expected:
            raise ValueError("Expected the entire remaining size")
        return self

    @property
    def long(self):
        return self.side == "long"


def grid(price: D, up: bool) -> D:
    # Main-dex BTC has szDecimals=5 and accepts all integer prices.
    return price.quantize(
        D("1") if price >= 10000 else D("0.1"), rounding=ROUND_CEILING if up else ROUND_FLOOR
    )


def check(condition, message):
    if not condition:
        raise HTTPException(409, message)


def scope(settings):
    if settings.btc_execution == "preview":
        return "preview"
    raw = f"{settings.environment}/{settings.subaccount_addr.lower()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def key(account, trade, purpose):
    seed = f"btc/v1/{account}/{trade}/{purpose}"
    return "0x" + hashlib.sha256(seed.encode()).hexdigest()[:32]


def stop_id(account, trade, px, qty):
    return key(account, trade, f"sl/{D(px):.1f}/{D(qty):.5f}")


def order_id(cmd):
    if cmd.action == "enter":
        # At most one entry per confirmation, even with a changed side or amount.
        return key(cmd.account, cmd.trade, "entry")
    if cmd.action == "stop":
        return stop_id(cmd.account, cmd.trade, cmd.price, cmd.quantity)
    return key(cmd.account, cmd.trade, f"{cmd.action}/{cmd.expected:.5f}")


def specs(cmd: Command) -> list[dict]:
    """The preview and signing path use the very same SDK arguments."""
    is_buy = cmd.long if cmd.action == "enter" else not cmd.long
    order = dict(
        coin=COIN,
        is_buy=is_buy,
        sz=float(cmd.quantity),
        limit_px=float(cmd.price),
        order_type={"limit": {"tif": "Ioc"}},
        reduce_only=cmd.action != "enter",
        cloid=order_id(cmd),
    )
    if cmd.action not in {"enter", "stop"}:
        return [order]
    px = cmd.price
    if cmd.action == "enter":
        px = grid(px * (D(".95") if cmd.long else D("1.05")), cmd.long)
    # Hyperliquid market triggers allow 10% slippage. The trigger is not a fill.
    cap = grid(px * (D(".90") if cmd.long else D("1.10")), not cmd.long)
    stop = dict(
        coin=COIN,
        is_buy=not cmd.long,
        sz=float(cmd.quantity),
        limit_px=float(cap),
        order_type={"trigger": {"triggerPx": float(px), "isMarket": True, "tpsl": "sl"}},
        reduce_only=True,
        cloid=stop_id(cmd.account, cmd.trade, px, cmd.quantity),
    )
    return [order, stop] if cmd.action == "enter" else [stop]


def header(settings, query):
    check(query.mode == settings.btc_execution, "Execution mode mismatch")
    check(abs(time.time() - query.issued) <= 15, "Expired request")
    if query.mode != "preview":
        check(not settings.dry_run and query.mode == settings.environment, "Wrong network")
    else:
        check(settings.dry_run, "Preview disabled")
    return dict(
        mode=query.mode,
        account=scope(settings),
        max_leverage=settings.btc_max_leverage,
        max_notional=str(settings.btc_max_notional_usd),
        max_risk_pct=str(settings.btc_max_risk_pct),
    )


def lookup(data, user, cloid):
    result = data._post({"type": "orderStatus", "user": user, "oid": cloid})
    if result["status"] == "unknownOid":
        return None
    check(result["status"] == "order", "Unknown venue order response")
    record = result["order"]
    order = record["order"]
    check(order["cloid"] == cloid and order["coin"] == COIN, "Venue order mismatch")
    return record


def venue_state(settings, trade):
    """Read fresh venue data. No SDK signing or private key needed here."""
    user = settings.subaccount_addr
    account = scope(settings)
    started = time.monotonic()
    data = HyperliquidDataClient(account_address=user, base_url=settings.api_url)
    meta = data.get_meta(COIN)
    check(int(meta["szDecimals"]) == 5, "BTC lot size changed")
    state = data._post({"type": "clearinghouseState", "user": user})
    open_orders = data._post({"type": "frontendOpenOrders", "user": user})
    positions = [x["position"] for x in state["assetPositions"] if D(x["position"]["szi"])]
    check(
        len(positions) <= 1 and all(p["coin"] == COIN for p in positions),
        "Unexpected positions on dedicated account",
    )
    pos = positions[0] if positions else {}
    size = D(pos.get("szi", 0))
    lev = pos.get("leverage", {})
    record = lookup(data, user, key(account, trade, "entry")) if trade else None
    opened = 0
    original = D(0)
    if size:
        check(record is not None, "Unowned BTC position")
        entry = record["order"]
        check(
            entry["side"] == ("B" if size > 0 else "A") and not entry["reduceOnly"],
            "Unexpected BTC side",
        )
        original = D(entry["origSz"]) - D(entry["sz"])
        check(0 < abs(size) <= original, "Unexpected BTC position size")
        opened = int(record["statusTimestamp"]) // 1000
    stop = None
    check(len(open_orders) <= 1, "Unexpected open orders")
    if open_orders:
        item = open_orders[0]
        check(
            trade
            and item["coin"] == COIN
            and item["reduceOnly"] is True
            and item["isTrigger"] is True
            and item["orderType"] == "Stop Market",
            "Unrelated resting order",
        )
        cloid = stop_id(account, trade, item["triggerPx"], item["origSz"])
        found = lookup(data, user, cloid)
        check(
            found and found["status"] == "open" and found["order"]["oid"] == item["oid"],
            "Unowned BTC stop",
        )
        if size:
            check(item["side"] == ("A" if size > 0 else "B"), "Stop side mismatch")
        stop = dict(price=item["triggerPx"], quantity=item["sz"], oid=item["oid"])
    book = data._post({"type": "l2Book", "coin": COIN})
    check(book["coin"] == COIN and -2 <= time.time() - book["time"] / 1000 <= 10, "Stale BTC book")
    bid, ask = (D(level[0]["px"]) for level in book["levels"])
    mark = D(str(data.get_mark(COIN)))
    check(0 < bid <= ask and mark > 0, "Invalid BTC book")
    check(time.monotonic() - started <= 10, "Stale BTC account snapshot")
    return dict(
        time=book["time"] // 1000,
        bid=str(bid),
        ask=str(ask),
        mark=str(mark),
        equity=state["marginSummary"]["accountValue"],
        available=state["withdrawable"],
        unrealized=pos.get("unrealizedPnl", "0"),
        size=str(size),
        entry=pos.get("entryPx"),
        leverage=lev.get("value"),
        cross=lev.get("type") == "cross",
        opened=opened,
        original=str(original),
        stop=stop,
        venue_max=int(meta["maxLeverage"]),
        entry_status=record["status"] if record else None,
    )


class MissedQuote(HTTPException):
    """Preflight observed a different price before any order was sent."""


def limits(settings, cmd, state):
    size = D(state["size"])
    bid, ask = D(state["bid"]), D(state["ask"])
    if cmd.action == "enter":
        check(
            not size and not state["stop"] and state["entry_status"] is None,
            "Account not flat or confirmation already used",
        )
        now = time.time()
        check(cmd.trade <= now < cmd.trade + 3 * HOUR, "Entry confirmation expired")
        check(
            cmd.leverage <= min(state["venue_max"], settings.btc_max_leverage),
            "BTC leverage above ceiling",
        )
        reference = ask if cmd.long else bid
        if (
            (ask > cmd.price if cmd.long else bid < cmd.price)
            or abs(cmd.price / reference - 1) > D(".002")
            or abs(cmd.price / D(state["mark"]) - 1) > D(".005")
        ):
            raise MissedQuote(409, "Pullback no longer executable")
        # At a better short fill the notional is higher. Include a small cushion.
        notional = cmd.quantity * max(cmd.price, reference) * (1 if cmd.long else D("1.002"))
        check(notional <= settings.btc_max_notional_usd, "Notional above ceiling")
        check(
            notional * (D(1) / cmd.leverage + D(".00065")) <= D(state["available"]),
            "Insufficient free margin",
        )
        check(
            notional * D(".0514") <= D(state["equity"]) * settings.btc_max_risk_pct / 100,
            "Estimated stop loss above risk ceiling",
        )
        return
    check(size == (cmd.expected if cmd.long else -cmd.expected), "BTC position changed")
    if cmd.action == "stop":
        check(state["stop"], "Cannot modify a missing BTC stop")
        old, mark = D(state["stop"]["price"]), D(state["mark"])
        check(
            old <= cmd.price < mark if cmd.long else mark < cmd.price <= old,
            "Stop must tighten and remain on the protective side",
        )
        check(old != cmd.price or D(state["stop"]["quantity"]) != cmd.quantity, "Unchanged stop")
    else:
        check(bid * D(".99") <= cmd.price <= ask * D("1.01"), "Exit cap outside tolerance")
        if cmd.action == "partial":
            check(
                state["stop"] and D(state["stop"]["quantity"]) >= abs(size),
                "Missing protection before partial exit",
            )


def signed_specs(cmd):
    return [dict(o, cloid=Cloid.from_str(o["cloid"])) for o in specs(cmd)]


def execution_client(settings):
    return HyperliquidExecutionClient(
        private_key=settings.api_wallet_priv.get_secret_value(),
        account_address=settings.master_addr,
        vault_address=settings.subaccount_addr,
        base_url=settings.api_url,
        perp_dexs=[],
        timeout=5,
    )


def outcomes(result):
    if not isinstance(result, dict) or result.get("status") != "ok":
        return []
    return result.get("response", {}).get("data", {}).get("statuses", [])


def filled(statuses):
    if statuses and isinstance(statuses[0], dict) and "filled" in statuses[0]:
        return D(statuses[0]["filled"]["totalSz"])
    return D(0)


def verify_entry(settings, client, cmd, statuses):
    """IOC children may be canceled after a partial fill. Never assume a stop exists."""
    known_size = filled(statuses)
    try:
        actual = venue_state(settings, cmd.trade)
        size = D(actual["size"])
        if not size:
            return "flat" if known_size else "no_fill"
        check((size > 0) == cmd.long and abs(size) <= cmd.quantity, "Unexpected entry fill")
        known_size = abs(size)
        stop = actual["stop"]
        if (
            actual["cross"]
            and actual["leverage"] == cmd.leverage
            and stop
            and D(stop["quantity"]) >= known_size
            and D(stop["price"]) == D(str(specs(cmd)[1]["order_type"]["trigger"]["triggerPx"]))
        ):
            return "protected"
    except Exception:
        if not known_size:
            raise
        # A known fill with unverifiable protection must be treated conservatively.
        log.error("BTC entry protection could not be verified, trade=%s", cmd.trade)
    return rescue(settings, client, cmd, known_size)


def rescue(settings, client, cmd, known_size):
    from .hyperliquid_execution_client import PositionSide

    log.critical("Attempting reduce-only emergency exit for BTC trade=%s", cmd.trade)
    client.exchange.set_expires_after(int(time.time() * 1000) + 10_000)
    client.close_position(
        COIN,
        PositionSide.LONG if cmd.long else PositionSide.SHORT,
        float(known_size),
        premium_bps=50,
        cloid=key(cmd.account, cmd.trade, f"rescue/{order_id(cmd)}"),
    )
    after = venue_state(settings, cmd.trade)
    check(not D(after["size"]), "EMERGENCY: BTC fill remains, verify the venue immediately")
    clear_orphan(client, after)
    return "emergency_flat"


def clear_orphan(client, state):
    # venue_state has confirmed the exact cloid of the sole resting stop.
    if not D(state["size"]) and state["stop"]:
        statuses = outcomes(client.exchange.cancel(COIN, state["stop"]["oid"]))
        check(statuses == ["success"], "Check remaining stop on flat BTC account")


def verify_reduction(settings, client, cmd):
    actual = venue_state(settings, cmd.trade)
    size = D(actual["size"])
    if not size:
        clear_orphan(client, actual)
        return "flat"
    check((size > 0) == cmd.long and abs(size) <= cmd.expected, "Unexpected residual BTC size")
    stop = actual["stop"]
    if not stop or D(stop["quantity"]) < abs(size):
        return rescue(settings, client, cmd, abs(size))
    if cmd.action == "stop":
        check(
            D(stop["price"]) == cmd.price and D(stop["quantity"]) == cmd.quantity,
            "BTC stop change not confirmed by the venue",
        )
        return "modified"
    return "reduced" if abs(size) < cmd.expected else "no_fill"


def submit(settings, cmd, state):
    client = execution_client(settings)
    orders = signed_specs(cmd)
    deadline = (cmd.issued + 15) * 1000
    if cmd.action == "enter":
        # Do not let a signed action survive into an hour with a new signal.
        deadline = min(
            deadline, (cmd.trade + 3 * HOUR) * 1000, (cmd.issued // HOUR + 1) * HOUR * 1000
        )
    check(time.time() * 1000 < deadline, "Request expired during preflight")
    client.exchange.set_expires_after(deadline)
    if cmd.action == "enter":
        updated = client.update_leverage(cmd.leverage, COIN, is_cross=True)
        check(updated.get("status") == "ok", "BTC leverage update rejected")
        check(time.time() * 1000 < deadline, "Entry expired during leverage update")
        try:
            statuses = outcomes(client.exchange.bulk_orders(orders, grouping="normalTpsl"))
        except Exception:
            # Even a timed-out request may have landed. Reconcile once, never resubmit.
            log.error("BTC entry response unknown, reconciling trade=%s", cmd.trade)
            statuses = []
        result = verify_entry(settings, client, cmd, statuses)
        if not statuses and result == "no_fill":
            raise HTTPException(502, "Uncertain entry result, reconcile BTC account")
        return result
    try:
        if cmd.action == "stop":
            spec = orders[0]
            client.exchange.modify_order(
                state["stop"]["oid"],
                COIN,
                spec["is_buy"],
                spec["sz"],
                spec["limit_px"],
                spec["order_type"],
                True,
                spec["cloid"],
            )
        else:
            client.exchange.bulk_orders(orders)
    except Exception:
        log.error("BTC exit response unknown, reconciling trade=%s", cmd.trade)
    # A transport acknowledgment is not evidence that the position changed.
    return verify_reduction(settings, client, cmd)


@router.post("/state")
def read_state(query: Query, request: Request):
    settings = request.app.state.settings
    result = header(settings, query)
    if query.mode != "preview":
        result.update(venue_state(settings, query.trade))
    return result


@router.post("/order")
def execute(cmd: Command, request: Request):
    settings = request.app.state.settings
    result = header(settings, cmd)
    check(cmd.account == result["account"], "Account mismatch")
    cloid = order_id(cmd)
    result.update(action=cmd.action, cloid=cloid)
    if cmd.mode == "preview":
        if cmd.action == "enter":
            check(cmd.leverage <= settings.btc_max_leverage, "BTC leverage above ceiling")
        return dict(result, status="dry_run", orders=specs(cmd))
    # Serialize even distinct confirmation IDs across daemon workers. The check
    # for a flat account must not race a second entry while the first is in flight.
    with open(settings.db_path + ".btc.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HTTPException(409, "BTC account busy, reconcile before retry") from None
        return place_once(cmd, request, result)


def place_once(cmd, request, result):
    settings = request.app.state.settings
    cloid = result["cloid"]
    store = request.app.state.idempotency
    nonce = f"btc:{cloid}"
    # A retry may refresh its issue time, but must not change the order economics.
    fingerprint = hashlib.sha256(cmd.model_dump_json(exclude={"issued"}).encode()).hexdigest()
    # A reservation with an unknown outcome is never recycled in this trading window.
    ticket = store.reserve(nonce, request.state.request_id, inflight_timeout_s=365 * 86400)
    if ticket.outcome == ReserveOutcome.DUPLICATE_COMPLETED:
        check(
            ticket.result and ticket.result.get("fingerprint") == fingerprint,
            "Conflicting command for an existing BTC order",
        )
        return dict(ticket.result, duplicate=True)
    check(ticket.outcome == ReserveOutcome.NEW, "Order pending, reconcile by cloid")
    try:
        state = venue_state(settings, cmd.trade)
        limits(settings, cmd, state)
    except MissedQuote:
        store.release(nonce)
        return dict(result, status="missed")
    except Exception:
        # No exchange mutation was attempted.
        store.release(nonce)
        raise
    result["status"] = submit(settings, cmd, state)
    result["fingerprint"] = fingerprint
    store.complete(nonce, result)
    log.info("BTC %s trade=%s cloid=%s result=%s", cmd.action, cmd.trade, cloid, result["status"])
    return result

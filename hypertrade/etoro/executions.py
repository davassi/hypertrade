"""Translate broker lookups into cumulative executions, never infer fills from an ACK."""

from decimal import Decimal

from .client import identifier, mapping, number, objects, require
from .models import STATUS, Order


def _open_fills(
    order: Order,
    data: dict,
    account_id: int,
) -> tuple[dict[int, Decimal], dict[int, int], list[tuple[Decimal, Decimal]]]:
    asset = data.get("asset")
    require(
        identifier(data.get("accountId")) == account_id
        and data.get("action") == "open"
        and data.get("transaction") == "buy"
        and data.get("type", "mkt") == "mkt"
        and isinstance(asset, dict)
        and identifier(asset.get("instrumentId")) == order.instrument_id
        and asset.get("symbol") == order.symbol
        and str(asset.get("settlementType")).lower() == order.product
        and str(asset.get("side")).lower() == "long"
        and type(asset.get("leverage")) is int
        and asset.get("leverage") == order.leverage
    )
    if order.requested_amount_usd is not None:
        require(
            data.get("requestType") == "byAmount"
            and str(data.get("orderCurrency")).lower() == "usd"
            and number(data.get("requestedAmount")) == order.requested_amount_usd
        )
    else:
        require(data.get("requestType", "byUnits") == "byUnits")
        if data.get("requestedUnits") is not None:
            require(number(data["requestedUnits"]) == order.requested_units)
    opened = {}
    opening_ids = {}
    fills = []
    for position in objects(data, "positionExecutions", optional=True):
        pid = identifier(position.get("positionId"))
        trade = mapping(position.get("openingData"))
        require(pid not in opened)
        # A v2 lookup can have a different top-level ID from the order
        # associated with each individual position in the v1 portfolio.
        opening_ids[pid] = identifier(trade.get("orderId"))
        require(order.opening_order_ids.get(pid, opening_ids[pid]) == opening_ids[pid])
        units = number(trade.get("units"))
        remaining = number(position.get("remainingUnits"), zero=True)
        require(remaining <= units)
        # A closed position can still carry its original remainingUnits in v2.
        opened[pid] = Decimal(0) if position.get("state") == "closed" else remaining
        fills.append((units, number(trade.get("avgPrice"))))
    require(set(order.position_ids).issubset(opened))
    return opened, opening_ids, fills


def _close_fills(order: Order, data: dict, account_id: int) -> list[tuple[Decimal, Decimal]]:
    require(
        identifier(data.get("CID")) == account_id
        and identifier(data.get("instrumentID")) == order.instrument_id
    )
    fills = []
    for row in objects(data, "positions", optional=True):
        require(identifier(row.get("positionID")) == order.position_ids[0])
        # eToro can include the targeted position before the close has executed.
        if row.get("occurred") and row.get("rate") is not None:
            fills.append((number(row.get("units")), number(row.get("rate"))))
    return fills


def execution(order: Order, data: dict, account_id: int) -> tuple[Order, dict[int, Decimal]]:
    """Validate identities and status before atomically updating any managed position."""
    opening_type = order.opening_order_type_id
    opening_ids = order.opening_order_ids
    if order.action == "open":
        order_id = identifier(data.get("orderId"))
        status = mapping(data.get("status"))
        code = status.get("id")
        error_code = status.get("errorCode")
        opened, opening_ids, fills = _open_fills(order, data, account_id)
        if opened:
            opening_type = identifier(data.get("etoroOrderTypeId"))
            require(order.opening_order_type_id in (None, opening_type))
    else:
        order_id = identifier(data.get("orderID"))
        code = data.get("statusID")
        error_code = data.get("errorCode")
        opened, fills = {}, _close_fills(order, data, account_id)
    code = identifier(code)
    require(order.order_id in (None, order_id) and code in STATUS)
    require(error_code is None or type(error_code) is int)
    total = sum((amount for amount, _ in fills), Decimal(0))
    # On a USD order the broker calculates the target units at execution time.
    # Do not compare the number of ETH to the requested dollars.
    target = order.requested_units
    if order.requested_amount_usd is not None:
        target = number(data.get("requestedUnits")) if fills else None
    require(order.filled_units <= total)
    if target is not None:
        require(total <= target)
    if code in (3, 5, 9, 10):
        require(total > 0)
    if code in (1, 2, 4, 7, 8, 11, 12):
        require(total == 0)
    state = STATUS[code]
    if code == 3:
        require(not error_code)
        # A best-effort order may finish with fewer than the requested units.
        if target is not None and total < target:
            state = "filled_partial"
    avg_price = sum(qty * price for qty, price in fills) / total if total else None
    updated = order.model_copy(
        update={
            "order_id": order_id,
            "status": state,
            "broker_status_id": code,
            "error_code": error_code or None,
            "filled_units": total,
            "avg_price": avg_price,
            "position_ids": sorted(opened) if order.action == "open" else order.position_ids,
            "opening_order_ids": opening_ids,
            "opening_order_type_id": opening_type,
            "detail": None,
            "retry_after": None,
        }
    )
    return updated, opened

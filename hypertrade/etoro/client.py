"""eToro Demo HTTP boundary. Fixed hosts and endpoints, one attempt per execution."""

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
from pydantic import AwareDatetime, TypeAdapter, ValidationError

from .config import Settings
from .models import AmountRule, InstrumentRules, Order, Position, Product, Refused, StopLimits
from .stops import margin_stop, stop_limits

_quote_time = TypeAdapter(AwareDatetime)


class BrokerError(Exception):
    """No response bodies, headers or underlying transport errors leave this boundary."""

    def __init__(self, status: int | None = None, retry_after: int | None = None):
        super().__init__("eToro Demo request failed")
        self.status = status
        self.retry_after = retry_after


def require(condition: bool) -> None:
    if not condition:
        raise BrokerError()


def identifier(value: object) -> int:
    if type(value) is not int or not 0 < value < 2**63:
        raise BrokerError()
    return value


def number(value: object, *, zero: bool = False) -> Decimal:
    # JSON numbers have already been decoded using parse_float=Decimal.
    if type(value) is not Decimal and type(value) is not int:
        raise BrokerError()
    amount = Decimal(value)
    require(amount.is_finite() and amount >= 0 and (zero or amount > 0))
    require(-28 <= amount.adjusted() <= 28 and len(amount.as_tuple().digits) <= 28)
    return amount


def objects(data: dict, key: str, *, optional: bool = False) -> list[dict]:
    items = data.get(key, [] if optional else None)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise BrokerError()
    return items


def mapping(value: object) -> dict:
    if not isinstance(value, dict):
        raise BrokerError()
    return value


def _percentage(value: object) -> Decimal | None:
    return None if value is None else number(value, zero=True)


def _rules(row: dict, currency: object) -> InstrumentRules:
    """Support spelling in both eToro's eligibility schema and its example responses."""
    instrument_id = identifier(row.get("instrumentId"))
    symbol = row.get("symbol")
    if not isinstance(symbol, str) or not 0 < len(symbol) <= 48:
        raise BrokerError()
    products: set[Product] = set()
    quantity = str(row.get("unitsQuantityType")).lower()
    fractional = quantity in ("fractional", "fractionalunits")
    units_allowed = (
        str(row.get("allowedOrderQuantityType")).lower() in ("unitsonly", "all", "both")
        and str(row.get("tradeUnitType")).lower() == "units"
        and (fractional or quantity in ("whole", "wholeunits"))
    )
    amounts_allowed = (
        isinstance(currency, str)
        and currency.upper() == "USD"
        and str(row.get("allowedOrderQuantityType")).lower() in ("amountonly", "all", "both")
        and str(row.get("tradeUnitType")).lower() == "units"
    )
    long_usd = []
    cfd_stops = {}
    can_open = row.get("allowOpenPosition") is True
    if can_open or row.get("leverageConfigs"):
        for config in objects(row, "leverageConfigs"):
            product = str(config.get("settlementType")).lower()
            values = config.get("leverageValues")
            if (
                product not in ("real", "cfd")
                or str(config.get("direction")).lower() != "long"
                or config.get("isPotential") is not False
                or not isinstance(values, list)
            ):
                continue
            leverages = {v for v in values if type(v) is int}
            if product == "cfd" and config.get("allowStopLossTakeProfit") is True:
                minimum = _percentage(config.get("minStopLossPercentage"))
                maximum = _percentage(config.get("maxStopLossPercentage"))
                if minimum is not None and maximum is not None:
                    for leverage in leverages & {1, 2}:
                        require(leverage not in cfd_stops)
                        cfd_stops[leverage] = StopLimits(
                            min_pct=minimum,
                            max_pct=maximum,
                            editable=config.get("allowEditStopLoss") is True,
                        )
            if not can_open:
                continue
            if units_allowed and 1 in leverages:
                products.add("real" if product == "real" else "cfd")
            if not amounts_allowed or config.get("minPositionAmount") is None:
                continue
            for leverage in sorted(leverages & {1, 2}):
                if leverage == 2 and (
                    product != "cfd" or config.get("allowStopLossTakeProfit") is not True
                ):
                    continue
                long_usd.append(
                    AmountRule(
                        product=product,
                        leverage=leverage,
                        min_amount_usd=number(config["minPositionAmount"], zero=True),
                        min_stop_loss_pct=_percentage(config.get("minStopLossPercentage")),
                        max_stop_loss_pct=_percentage(config.get("maxStopLossPercentage")),
                    )
                )
    close = row.get("allowClosePosition") is True
    return InstrumentRules(
        symbol=symbol,
        instrument_id=instrument_id,
        long_1x_products=sorted(products),
        long_usd=long_usd,
        cfd_stops=cfd_stops,
        fractional_units=fractional,
        max_units=number(row.get("maxUnitsPerOrder"), zero=True),
        allow_close=close,
        allow_reduce=close and row.get("allowPartialClosePosition") is True and units_allowed,
    )


@dataclass
class Portfolio:
    positions: list[dict]
    opens: list[dict]
    closes: list[dict]
    account_id: int

    def _match(self, position: Position) -> dict | None:
        """Only match a specific, independently registered, direct long position."""
        rows = [p for p in self.positions if p.get("positionID") == position.position_id]
        if not rows:
            return None
        require(len(rows) == 1)
        row = rows[0]
        if not (
            type(row.get("positionID")) is int
            and type(row.get("CID")) is int
            and row.get("CID") == self.account_id
            and type(row.get("instrumentID")) is int
            and row.get("instrumentID") == position.instrument_id
            and type(row.get("orderID")) is int
            and row.get("orderID") == position.opening_order_id
            and type(row.get("orderType")) is int
            and row.get("orderType") == position.opening_order_type_id
            and type(row.get("mirrorID")) is int
            and row.get("mirrorID") == 0
            and row.get("parentPositionID", 0) == 0
            and row.get("isDetached", False) is False
            and row.get("isBuy") is True
            and type(row.get("leverage")) is not bool
            and row.get("leverage") == position.leverage
            and type(row.get("settlementTypeID")) is int
            and row.get("settlementTypeID") == (1 if position.product == "real" else 0)
        ):
            raise Refused(409, "Portfolio position no longer matches the managed position")
        return row

    def balance(self, position: Position) -> Decimal | None:
        row = self._match(position)
        return number(row.get("units"), zero=True) if row is not None else None

    def current(self, position: Position) -> Position | None:
        """Report the broker's current stop, which may differ from the original request."""
        row = self._match(position)
        if row is None:
            return None
        units = number(row.get("units"), zero=True)
        if not units:
            return None
        stop = None
        if row.get("isNoStopLoss") is False and row.get("stopLossRate") is not None:
            stop = number(row["stopLossRate"], zero=True) or None
        return position.model_copy(update={"units": units, "stop_loss_rate": stop})

    def replacement_stop(
        self, position: Position, rules: InstrumentRules, expected: Decimal
    ) -> Decimal:
        row = self._match(position)
        if (
            row is None
            or position.product != "cfd"
            or row.get("isNoStopLoss") is not False
            or row.get("isTslEnabled") is not False
            or number(row.get("stopLossRate")) != expected
            or number(row.get("units")) != position.units
        ):
            raise Refused(409, "Expected an unchanged CFD position with a fixed stop")
        if number(row.get("openConversionRate")) != 1:
            raise Refused(422, "Editing a converted margin requires a verified conversion rate")
        margin = min(number(row.get("amount")), number(row.get("initialAmountInDollars")))
        return margin_stop(
            number(row.get("openRate")),
            position.leverage,
            stop_limits(rules, position.leverage, edit=True),
            booked_margin_per_unit=margin / position.units,
        )

    def stop_confirmed(self, position: Position, rate: Decimal) -> bool:
        row = self._match(position)
        return (
            row is not None
            and row.get("isNoStopLoss") is False
            and row.get("isTslEnabled") is False
            and number(row.get("units")) == position.units
            and number(row.get("stopLossRate")) == rate
        )

    def closing(self, position_id: int) -> bool:
        # Multi-position close entries may omit individual IDs. Treat an
        # undetermined target as a conflict, never as permission to sell again.
        for row in self.closes:
            target = row.get("positionID")
            if type(target) is not int or target <= 0 or target == position_id:
                return True
        return False


class DemoClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        if settings.mode == "paper" or not settings.api_key or not settings.user_key:
            raise ValueError("A Demo configuration is required")
        self.writable = settings.mode == "demo"
        self.allow_2x = settings.allow_2x
        self.http = httpx.Client(
            base_url="https://public-api.etoro.com/api/",
            headers={
                "x-api-key": settings.api_key.get_secret_value(),
                "x-user-key": settings.user_key.get_secret_value(),
                "Accept": "application/json",
            },
            transport=transport,
            timeout=5.0,
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self.http.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        reference: str | None = None,
        expected: int = 200,
        **kwargs,
    ) -> dict:
        try:
            response = self.http.request(
                method, path, headers={"x-request-id": reference or str(uuid4())}, **kwargs
            )
        except httpx.HTTPError:
            raise BrokerError() from None
        if response.status_code != expected:
            delay = response.headers.get("Retry-After", "")
            seconds = int(delay) if delay.isascii() and delay.isdigit() and len(delay) < 9 else None
            raise BrokerError(response.status_code, seconds)
        try:
            data = json.loads(response.content, parse_float=Decimal)
        except (ValueError, RecursionError):
            raise BrokerError() from None
        return mapping(data)

    def account_id(self) -> int:
        try:
            return identifier(self._request("GET", "v1/me").get("demoCid"))
        except BrokerError as exc:
            if exc.status != 403:
                raise
        # A Demo trading key can lack profile access. This authenticated
        # snapshot includes the Demo CID even when there are no positions.
        snapshot = self._request("GET", "v1/trading/info/demo/aggregate-portfolio")
        return identifier(snapshot.get("cid"))

    def portfolio(self, account_id: int) -> Portfolio:
        data = mapping(
            self._request("GET", "v1/trading/info/demo/portfolio").get("clientPortfolio")
        )
        return Portfolio(
            objects(data, "positions"),
            objects(data, "orders") + objects(data, "ordersForOpen"),
            objects(data, "ordersForClose") + objects(data, "ordersForCloseMultiple"),
            account_id,
        )

    def eligibility(self, symbol: str, instrument_id: int | None = None) -> InstrumentRules:
        selector = {"instrumentIds": [instrument_id]} if instrument_id else {"symbols": [symbol]}
        data = self._request(
            "POST", "v2/trading/info/demo/eligibility", json={**selector, "currency": "USD"}
        )
        rows = objects(data, "eligibilities")
        if (
            len(rows) != 1
            or rows[0].get("symbol") != symbol
            or data.get("notFoundSymbols")
            or data.get("notFoundInstrumentIds")
        ):
            raise Refused(422, "Unknown or ambiguous eToro instrument")
        rules = _rules(rows[0], data.get("currency"))
        if instrument_id is not None and rules.instrument_id != instrument_id:
            raise Refused(409, "Instrument ID changed")
        return rules

    def quote(self, instrument_id: int) -> tuple[Decimal, Decimal]:
        data = self._request(
            "GET", "v1/market-data/instruments/rates", params={"instrumentIds": instrument_id}
        )
        rates = objects(data, "rates")
        require(len(rates) == 1 and identifier(rates[0].get("instrumentID")) == instrument_id)
        row = rates[0]
        try:
            observed = _quote_time.validate_python(row.get("date"), strict=False)
        except ValidationError:
            raise BrokerError() from None
        age = (datetime.now(timezone.utc) - observed).total_seconds()
        bid, ask = number(row.get("bid")), number(row.get("ask"))
        require(-2 <= age <= 15 and bid <= ask)
        return bid, ask

    def edit_stop(self, order: Order) -> str:
        if not self.writable:
            raise Refused(403, "Demo execution is disabled")
        require(order.action == "set_margin_stop" and order.product == "cfd")
        rate = order.stop_loss_rate
        if rate is None or rate <= 0 or len(order.position_ids) != 1:
            raise BrokerError()
        target = identifier(order.position_ids[0])
        receipt = self._request(
            "PATCH",
            f"v2/trading/demo/positions/{target}",
            reference=order.reference_id,
            expected=202,
            json={"stopLossRate": float(rate), "stopLossType": "fixed"},
        )
        require(identifier(receipt.get("positionId")) == target)
        require(receipt.get("referenceId") == order.reference_id)
        try:
            return str(UUID(str(receipt.get("operationId"))))
        except ValueError:
            raise BrokerError() from None

    def submit(self, order: Order, account_id: int) -> int:
        if not self.writable:
            raise Refused(403, "Demo execution is disabled")
        if order.action == "open":
            sizing: dict[str, float | str] = {}
            if order.requested_amount_usd is not None:
                require(order.requested_units is None)
                sizing.update(amount=float(order.requested_amount_usd), orderCurrency="usd")
            elif order.requested_units is not None:
                sizing["units"] = float(order.requested_units)
            else:
                raise BrokerError()
            if order.leverage == 2:
                if not self.allow_2x:
                    raise Refused(403, "Leveraged Demo entries disabled")
                require(order.product == "cfd" and order.requested_amount_usd is not None)
            if order.product == "cfd":
                if order.stop_loss_rate is None or order.stop_loss_rate <= 0:
                    raise BrokerError()
                sizing.update(stopLossRate=float(order.stop_loss_rate), stopLossType="fixed")
            data = self._request(
                "POST",
                "v3/trading/execution/demo/orders",
                reference=order.reference_id,
                expected=202,
                json={
                    "action": "open",
                    "transaction": "buy",
                    "instrumentId": order.instrument_id,
                    "settlementType": order.product,
                    "orderType": "mkt",
                    "leverage": order.leverage,
                    **sizing,
                },
            )
            require(data.get("referenceId", order.reference_id) == order.reference_id)
            return identifier(data.get("orderId"))
        require(order.action in ("reduce", "close"))
        target = order.position_ids[0]
        body: dict[str, int | float | None] = {"InstrumentID": order.instrument_id}
        if order.action == "reduce":
            if order.requested_units is None:
                raise BrokerError()
            body["UnitsToDeduct"] = float(order.requested_units)
        close = mapping(
            self._request(
                "POST",
                f"v1/trading/execution/demo/market-close-orders/positions/{target}",
                reference=order.reference_id,
                json=body,
            ).get("orderForClose")
        )
        require(
            identifier(close.get("CID")) == account_id
            and identifier(close.get("positionID")) == target
            and identifier(close.get("instrumentID")) == order.instrument_id
        )
        return identifier(close.get("orderID"))

    def lookup(self, order: Order) -> dict:
        if order.action == "open":
            query = (
                {"orderId": order.order_id}
                if order.order_id
                else {"referenceId": order.reference_id}
            )
            return self._request("GET", "v2/trading/info/demo/orders:lookup", params=query)
        require(order.action in ("reduce", "close") and order.order_id is not None)
        return self._request("GET", f"v1/trading/info/demo/close-orders/{order.order_id}")

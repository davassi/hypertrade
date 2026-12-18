"""Coordinate preflight, at-most-once submission and read-only reconciliation."""

import logging
from threading import Lock
from typing import Any
from uuid import uuid4

import httpx

from ..logging import format_log_context
from .client import BrokerError, DemoClient
from .config import Settings
from .executions import execution
from .ledger import Ledger
from .models import (
    Account,
    InstrumentRules,
    Open,
    Order,
    OrderCommand,
    Positions,
    Reduce,
    Refused,
    SetMarginStop,
)
from .stops import margin_stop, stop_limits

log = logging.getLogger("uvicorn.error")


class Executor:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self.ledger = Ledger(settings.database)
        self.client = None if settings.mode == "paper" else DemoClient(settings, transport)
        self._account_id: int | None = None
        self._bind_lock = Lock()

    def connect(self) -> int:
        """Bind once per instance to eToro's stable Demo CID, not the rotating user key."""
        with self._bind_lock:
            if self._account_id is None:
                account_id = self.client.account_id() if self.client else 0
                self.ledger.bind(f"demo:{account_id}" if self.client else "paper")
                self._account_id = account_id
            return self._account_id

    def close(self) -> None:
        if self.client:
            self.client.close()

    def account(self, strategy: str) -> Account:
        if self.client:
            book = self.client.portfolio(self.connect())
            counts = len(book.positions), len(book.opens), len(book.closes)
        else:
            counts = len(self.ledger.positions(strategy)), 0, 0
        return Account(
            mode=self.settings.mode,
            entries_enabled=self.settings.entries_enabled and self.settings.mode != "read_only",
            position_count=counts[0],
            pending_open_count=counts[1],
            pending_close_count=counts[2],
        )

    def rules(self, symbol: str) -> InstrumentRules:
        if not self.client:
            raise Refused(409, "Broker rules are unavailable in paper mode")
        return self.client.eligibility(symbol)

    def positions(self, strategy: str) -> Positions:
        owned = self.ledger.positions(strategy)
        if self.client and owned:
            book = self.client.portfolio(self.connect())
            owned = [current for p in owned if (current := book.current(p)) is not None]
        return Positions(mode=self.settings.mode, strategy_id=strategy, positions=owned)

    def _prepare(self, cmd: OrderCommand) -> Order:
        fields: dict[str, Any] = {
            "command_id": cmd.command_id,
            "strategy_id": cmd.strategy_id,
            "action": cmd.action,
            "mode": self.settings.mode,
            "reference_id": str(uuid4()),
        }
        if isinstance(cmd, Open):
            if not self.settings.entries_enabled:
                raise Refused(403, "New entries disabled")
            if cmd.leverage == 2 and not self.settings.allow_2x:
                raise Refused(403, "Leveraged Demo entries disabled")
            if cmd.amount_usd is not None and not self.client:
                raise Refused(422, "USD sizing requires Demo execution")
            if cmd.stop_loss_rate is not None and not self.client:
                raise Refused(422, "Fixed stops require Demo execution")
            instrument_id = None
            stop = None
            if self.client:
                rules = self.client.eligibility(cmd.symbol)
                if cmd.amount_usd is not None:
                    eligible = [
                        rule
                        for rule in rules.long_usd
                        if rule.product == cmd.product and rule.leverage == cmd.leverage
                    ]
                    if len(eligible) != 1 or cmd.amount_usd < eligible[0].min_amount_usd:
                        raise Refused(422, "Product, leverage or USD amount is not eligible")
                elif cmd.product not in rules.long_1x_products:
                    raise Refused(422, "Product is not eligible for a long 1x unit order")
                elif (
                    cmd.units is None
                    or cmd.units > rules.max_units
                    or (not rules.fractional_units and cmd.units % 1)
                ):
                    raise Refused(422, "Opening quantity is not allowed for this instrument")
                instrument_id = rules.instrument_id
                if cmd.product == "cfd":
                    limits = stop_limits(rules, cmd.leverage)
                    bid, ask = self.client.quote(instrument_id)
                    stop = margin_stop(ask, cmd.leverage, limits, requested=cmd.stop_loss_rate)
                    if stop >= bid:
                        raise Refused(422, "The stop must be below the current bid")
            return Order(
                **fields,
                symbol=cmd.symbol,
                product=cmd.product,
                instrument_id=instrument_id,
                requested_units=cmd.units,
                requested_amount_usd=cmd.amount_usd,
                leverage=cmd.leverage,
                stop_loss_rate=stop,
            )

        if isinstance(cmd, SetMarginStop) and not self.client:
            raise Refused(422, "Stop changes require Demo execution")
        pos = self.ledger.owned(cmd.strategy_id, cmd.position_id)
        if isinstance(cmd, Reduce) and cmd.units >= pos.units:
            raise Refused(
                422, "A reduction must leave a positive balance. Use close for a full exit"
            )
        if self.client:
            book = self.client.portfolio(self.connect())
            if book.closing(pos.position_id) or book.balance(pos) != pos.units:
                raise Refused(409, "Position balance changed or close already pending")
            rules = self.client.eligibility(pos.symbol, pos.instrument_id)
            if isinstance(cmd, SetMarginStop):
                stop = book.replacement_stop(pos, rules, cmd.expected_stop_loss_rate)
                bid, _ = self.client.quote(rules.instrument_id)
                if stop >= bid:
                    raise Refused(422, "The stop must be below the current bid")
                return Order(
                    **fields,
                    instrument_id=pos.instrument_id,
                    symbol=pos.symbol,
                    product=pos.product,
                    leverage=pos.leverage,
                    position_ids=[pos.position_id],
                    requested_units=None,
                    before_units=pos.units,
                    stop_loss_rate=stop,
                )
            if not rules.allow_close or (isinstance(cmd, Reduce) and not rules.allow_reduce):
                raise Refused(422, "This exit is not permitted for this instrument")
            if isinstance(cmd, Reduce) and (
                cmd.units > rules.max_units or (not rules.fractional_units and cmd.units % 1)
            ):
                raise Refused(422, "Reduction quantity is not allowed for this instrument")
        return Order(
            **fields,
            instrument_id=pos.instrument_id,
            symbol=pos.symbol,
            product=pos.product,
            leverage=pos.leverage,
            position_ids=[pos.position_id],
            requested_units=cmd.units if isinstance(cmd, Reduce) else pos.units,
            before_units=pos.units,
        )

    def submit(self, cmd: OrderCommand) -> Order:
        """Validate, persist and submit a command at most once per ledger."""
        if self.settings.mode == "read_only":
            raise Refused(403, "Read-only mode cannot submit orders")
        account_id = self.connect()
        existing = self.ledger.duplicate(cmd)
        if existing:
            return existing
        try:
            prepared = self._prepare(cmd)
        except (Refused, BrokerError):
            # A concurrent copy may have completed the operation during
            # preflight, removing the very position we were validating.
            existing = self.ledger.duplicate(cmd)
            if existing:
                return existing
            raise
        order, send = self.ledger.reserve(cmd, prepared)
        if not send or not self.client:
            return order
        if isinstance(cmd, SetMarginStop) and cmd.expected_stop_loss_rate == order.stop_loss_rate:
            return self.ledger.save(order, order.model_copy(update={"status": "stop_confirmed"}))

        log.info(
            "eToro Demo submit %s",
            format_log_context(
                command=cmd.command_id, action=cmd.action, reference=order.reference_id
            ),
        )
        try:
            if order.action == "set_margin_stop":
                receipt = {"operation_id": self.client.edit_stop(order)}
            else:
                receipt = {"order_id": self.client.submit(order, account_id)}
        except BrokerError as exc:
            # Only definite rejections are terminal. Never forget a possibly sent
            # command, even when eToro returned a timeout, 5xx or malformed ACK.
            if exc.status in {400, 401, 403, 422, 429}:
                rejected = order.model_copy(
                    update={
                        "status": "rejected",
                        "detail": f"eToro HTTP {exc.status}",
                        "retry_after": exc.retry_after,
                    }
                )
                return self.ledger.save(order, rejected)
            log.warning("eToro Demo submission uncertain, command=%s", cmd.command_id)
            if order.action != "open":
                order = self.ledger.save(
                    order, order.model_copy(update={"status": "review_required"})
                )
        else:
            accepted = order.model_copy(update={**receipt, "status": "pending"})
            order = self.ledger.save(order, accepted)
        return self.reconcile(order)

    def verify_close(self, order: Order, candidate_id: int) -> Order:
        """Recover a lost exit ACK only if eToro independently proves its identity."""
        if not self.client or order.action not in ("reduce", "close"):
            raise Refused(409, "Only a Demo close order can be verified")
        if order.order_id == candidate_id:
            return self.reconcile(order)
        if order.terminal or order.order_id is not None:
            raise Refused(409, "This command already has a known result or order ID")
        candidate = order.model_copy(update={"order_id": candidate_id})
        data = self.client.lookup(candidate)
        if data.get("referenceID") != order.reference_id:
            raise Refused(409, "eToro did not confirm the original request reference")
        verified, _ = execution(candidate, data, self.connect())
        return self.ledger.save(order, verified)

    def reconcile(self, order: Order) -> Order:
        """One lookup per poll. This path can never send or resubmit a trade."""
        if order.terminal or not self.client:
            return order
        try:
            if order.action == "set_margin_stop":
                pos = self.ledger.owned(order.strategy_id, order.position_ids[0])
                book = self.client.portfolio(self.connect())
                if order.stop_loss_rate is None or not book.stop_confirmed(
                    pos, order.stop_loss_rate
                ):
                    return order.model_copy(update={"detail": "Stop change not yet confirmed"})
                return self.ledger.save(
                    order, order.model_copy(update={"status": "stop_confirmed", "detail": None})
                )
            if order.action != "open" and not order.order_id:
                # The close endpoint does not promise lookup by reference.
                # A changed balance alone cannot prove which order caused it.
                pid = order.position_ids[0]
                pos = self.ledger.owned(order.strategy_id, pid)
                book = self.client.portfolio(self.connect())
                return order.model_copy(
                    update={
                        "status": "review_required",
                        "observed_units": book.balance(pos),
                        "pending_close": book.closing(pid),
                        "detail": "Missing close order ID. Verify the Demo account before proceeding.",
                    }
                )
            data = self.client.lookup(order)
            updated, opened = execution(order, data, self.connect())
        except BrokerError as exc:
            return order.model_copy(
                update={
                    "detail": "Unable to confirm execution. Poll this command ID again.",
                    "retry_after": exc.retry_after,
                }
            )
        result = self.ledger.save(order, updated, opened)
        log.info(
            "eToro Demo status %s",
            format_log_context(
                command=order.command_id, order_id=result.order_id, status=result.status
            ),
        )
        return result

"""Native bot commands and the public, credential-free execution record."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    computed_field,
    model_validator,
)

Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,95}$")]
Symbol = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_./-]{0,47}$")]
Product = Literal["real", "cfd"]  # Settlement type. Neither selects a live account.
Leverage = Annotated[int, Field(strict=True, ge=1, le=2)]
BrokerID = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


def decimal_text(value: Decimal) -> str:
    """One exact spelling for storage, replies and command comparisons."""
    return "0" if value.is_zero() else format(value.normalize(), "f")


def _check_precision(value: Decimal) -> Decimal:
    # Combining decimal_places=10 with max_digits=15 would reject six-digit
    # whole quantities, even when there are no fractional digits at all.
    if value != value.quantize(Decimal("0.0000000001")):
        raise ValueError("Use at most 10 decimal places")
    return value


Number = Annotated[Decimal, PlainSerializer(decimal_text, return_type=str, when_used="json")]
Units = Annotated[
    Number, Field(gt=0, max_digits=15, allow_inf_nan=False), AfterValidator(_check_precision)
]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    command_id: Identifier
    strategy_id: Identifier


class Open(Command):
    action: Literal["open"]
    symbol: Symbol
    product: Product
    side: Literal["long"]
    units: Units | None = None
    leverage: Leverage = 1
    amount_usd: Annotated[Number, Field(gt=0, max_digits=15, decimal_places=2)] | None = None
    stop_loss_rate: Units | None = None

    @model_validator(mode="after")
    def check_open(self):
        if (self.units is None) == (self.amount_usd is None):
            raise ValueError("Specify exactly one of units or amount_usd")
        if self.leverage == 2:
            if self.product != "cfd" or self.amount_usd is None:
                raise ValueError("2x requires a USD-sized CFD")
        if self.stop_loss_rate is not None and self.product != "cfd":
            raise ValueError("Explicit stop loss is supported for CFDs only")
        return self


class Reduce(Command):
    action: Literal["reduce"]
    position_id: BrokerID
    units: Units


class Close(Command):
    action: Literal["close"]
    position_id: BrokerID


class SetMarginStop(Command):
    """Apply the margin policy to one owned CFD, conditional on its observed stop."""

    action: Literal["set_margin_stop"]
    position_id: BrokerID
    expected_stop_loss_rate: Units


class CloseReceipt(BaseModel):
    """A candidate broker ID for read-only verification, never an execution command."""

    model_config = ConfigDict(extra="forbid")
    order_id: BrokerID


OrderCommand = Annotated[Open | Reduce | Close | SetMarginStop, Field(discriminator="action")]

# 5 (PartiallyFilled) is still live. 9 and 10 include fills but are terminal.
STATUS = {
    1: "pending",
    2: "pending",
    3: "filled",
    4: "rejected",
    5: "partial",
    6: "pending_cancel",
    7: "cancelled",
    8: "expired",
    9: "cancelled_partial",
    10: "rejected_partial",
    11: "waiting_for_market",
    12: "pending",
}
TERMINAL = frozenset(STATUS[n] for n in (3, 4, 7, 8, 9, 10)) | {
    "filled_partial",
    "stop_confirmed",
    "superseded",
}


class Instrument(BaseModel):
    symbol: str
    instrument_id: int | None
    product: Product
    leverage: Leverage = 1


class Position(Instrument):
    strategy_id: str
    position_id: int
    units: Number
    opening_order_id: int | None
    opening_order_type_id: int | None
    stop_loss_rate: Number | None = None


class Order(Instrument):
    """Stored snapshot. A nonterminal result must never authorize resubmission."""

    command_id: str
    strategy_id: str
    action: Literal["open", "reduce", "close", "set_margin_stop"]
    mode: Literal["paper", "demo"]
    reference_id: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    order_id: int | None = None
    operation_id: str | None = None
    status: str = "unknown"
    broker_status_id: int | None = None
    error_code: int | None = None
    requested_units: Number | None
    requested_amount_usd: Number | None = None
    stop_loss_rate: Number | None = None
    filled_units: Number = Decimal(0)
    avg_price: Number | None = None
    position_ids: list[int] = Field(default_factory=list)
    opening_order_ids: dict[int, int] = Field(default_factory=dict)
    opening_order_type_id: int | None = None
    before_units: Number | None = None
    observed_units: Number | None = None
    pending_close: bool | None = None
    detail: str | None = None
    retry_after: int | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL


class Positions(BaseModel):
    mode: str
    strategy_id: str
    positions: list[Position]


class Account(BaseModel):
    mode: str
    entries_enabled: bool
    position_count: int
    pending_open_count: int
    pending_close_count: int


class AmountRule(BaseModel):
    product: Product
    leverage: Leverage
    min_amount_usd: Number
    min_stop_loss_pct: Number | None = None
    max_stop_loss_pct: Number | None = None


class StopLimits(BaseModel):
    min_pct: Number
    max_pct: Number
    editable: bool


class InstrumentRules(BaseModel):
    symbol: str
    instrument_id: int
    long_1x_products: list[Product]
    long_usd: list[AmountRule]
    cfd_stops: dict[int, StopLimits]
    fractional_units: bool
    max_units: Number
    allow_close: bool
    allow_reduce: bool


class Refused(Exception):
    """A local, safe-to-display refusal, before any new execution request."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status

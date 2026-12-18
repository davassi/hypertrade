"""Fixed stops for eToro Demo long CFDs. Percentages refer to invested margin."""

from decimal import ROUND_CEILING, Decimal, InvalidOperation

from .models import InstrumentRules, Refused, StopLimits

MAX_MARGIN_LOSS_PCT = Decimal("50")


def stop_limits(rules: InstrumentRules, leverage: int, *, edit: bool = False) -> StopLimits:
    limits = rules.cfd_stops.get(leverage)
    if not limits or (edit and not limits.editable):
        raise Refused(422, "No applicable eToro CFD stop limits")
    if not 0 <= limits.min_pct <= limits.max_pct or limits.min_pct > MAX_MARGIN_LOSS_PCT:
        raise Refused(422, "The broker stop range is incompatible with the margin cap")
    return limits


def margin_stop(
    price: Decimal,
    leverage: int,
    limits: StopLimits,
    *,
    requested: Decimal | None = None,
    booked_margin_per_unit: Decimal | None = None,
) -> Decimal:
    """Round toward a tighter stop. Never count extra collateral as initial margin."""
    margin = price / leverage
    if booked_margin_per_unit is not None:
        margin = min(margin, booked_margin_per_unit)
    cap = min(MAX_MARGIN_LOSS_PCT, limits.max_pct)
    lower = price - margin * cap / 100
    upper = price - margin * limits.min_pct / 100
    rate = requested
    if rate is None:
        # Retain finer quotes (FX, low-priced assets) and at least cents.
        digits = min(10, max(2, -price.as_tuple().exponent))
        try:
            rate = lower.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_CEILING)
        except InvalidOperation:
            raise Refused(422, "Unsupported stop precision") from None
    if not (0 < rate < price and lower <= rate <= upper):
        raise Refused(422, "Stop is outside the permitted margin range")
    return rate

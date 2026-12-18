from datetime import UTC, datetime
from decimal import Decimal

from polymarket.models.perps.types import PerpsKnownInstrumentCategory


def parse_uint64(value: object) -> int:
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and len(value) <= 20
        and (value == "0" or not value.startswith("0"))
    ):
        value = int(value)
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError("expected an unsigned 64-bit integer")
    return value


def _parse_instrument_category(value: object) -> object:
    if not isinstance(value, str) or not value:
        raise ValueError("expected a nonempty instrument category")
    try:
        return PerpsKnownInstrumentCategory(value)
    except ValueError:
        return value


def _coerce_decimalish(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, bool):
        msg = f"expected decimal-ish value, got bool {value!r}"
        raise ValueError(msg)
    if isinstance(value, Decimal | str):
        return value
    if isinstance(value, int | float):
        return str(value)
    msg = f"expected decimal-ish value, got {type(value).__name__}"
    raise ValueError(msg)


def _parse_epoch_ms(value: object) -> object:
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"expected epoch-ms timestamp, got {type(value).__name__}"
        raise ValueError(msg)
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError) as error:
        msg = f"invalid epoch-ms timestamp: {value!r}"
        raise ValueError(msg) from error


def _parse_event_horizon(value: object) -> object:
    # Zero attests no event horizon; it is not an event at the Unix epoch.
    if isinstance(value, int) and not isinstance(value, bool) and value == 0:
        return None
    return _require_epoch_ms(value)


def _require_epoch_ms(value: object) -> object:
    parsed = _parse_epoch_ms(value)
    if parsed is None:
        msg = "expected epoch-ms timestamp, got None"
        raise ValueError(msg)
    return parsed


def _require_builder_fee_rate(value: Decimal) -> Decimal:
    if not value.is_finite() or value.is_signed():
        raise ValueError("fee_rate must be a non-negative finite decimal")
    if int(value.as_tuple().exponent) < -28:
        raise ValueError("fee_rate must have at most 28 decimal places")
    return value


# The API reports an unarmed auto-cancel schedule as a `0` deadline.
def _parse_auto_cancel_deadline(value: object) -> object:
    if isinstance(value, int) and not isinstance(value, bool) and value == 0:
        return None
    return _parse_epoch_ms(value)


def _parse_tx_hash(value: object) -> object:
    if value in ("", "0x"):
        return None
    return value


__all__ = [
    "_parse_instrument_category",
    "_coerce_decimalish",
    "_parse_auto_cancel_deadline",
    "_parse_epoch_ms",
    "_parse_event_horizon",
    "_parse_tx_hash",
    "_require_builder_fee_rate",
    "_require_epoch_ms",
]

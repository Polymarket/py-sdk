from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast


def parse_order_book_hash(value: object) -> str | None:
    """Parse the optional legacy book hash.

    A missing, empty or non-string hash parses as ``None``: the hash is legacy,
    so it must never fail the book or event that carries it.
    """
    if isinstance(value, str) and value:
        return value
    return None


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


def _coerce_optional_decimalish(value: object) -> object:
    """Coerce a decimal-ish value, treating an empty string as absent.

    Streaming messages use ``""`` for optional decimal fields that have no
    value (for example ``fee_rate_bps`` on a trade with no fee), so an empty
    string maps to ``None`` instead of failing decimal parsing.
    """
    if value == "":
        return None
    return _coerce_decimalish(value)


def _parse_epoch_ms_timestamp(value: object) -> object:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        msg = f"expected epoch-ms timestamp string, got {type(value).__name__}"
        raise ValueError(msg)
    # Unsigned digits only; int() alone would accept "-1", "+1", " 1 ", etc.
    if not value.isdecimal():
        msg = f"invalid epoch-ms timestamp: {value!r}"
        raise ValueError(msg)
    ms = int(value)
    try:
        return datetime.fromtimestamp(ms / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError) as error:
        msg = f"invalid epoch-ms timestamp: {value!r}"
        raise ValueError(msg) from error


def _parse_epoch_ms_or_iso_timestamp(value: object) -> object:
    """Permissive timestamp parser.

    Accepts ``int`` (epoch ms), digit-string (epoch ms), and ISO-8601 strings.
    Returns ``datetime`` (UTC-aware for epoch inputs; the string's own tz for
    ISO inputs). Empty string / None / boolean / unknown shapes all surface
    via ``ValueError``.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, bool):
        msg = f"expected timestamp, got bool {value!r}"
        raise ValueError(msg)
    if isinstance(value, int):
        try:
            return datetime.fromtimestamp(value / 1000, tz=UTC)
        except (OverflowError, OSError, ValueError) as error:
            msg = f"invalid epoch-ms timestamp: {value!r}"
            raise ValueError(msg) from error
    if isinstance(value, str):
        if value.isdecimal():
            ms = int(value)
            try:
                return datetime.fromtimestamp(ms / 1000, tz=UTC)
            except (OverflowError, OSError, ValueError) as error:
                msg = f"invalid epoch-ms timestamp: {value!r}"
                raise ValueError(msg) from error
        try:
            return datetime.fromisoformat(value)
        except ValueError as error:
            msg = f"invalid timestamp: {value!r}"
            raise ValueError(msg) from error
    msg = f"expected epoch-ms or ISO timestamp, got {type(value).__name__}"
    raise ValueError(msg)


_EPOCH_MS_THRESHOLD = 10**11
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _prefer_match_time_micro(data: object) -> object:
    """Replace ``match_time`` with the exact ``match_time_micro`` instant when present.

    ``match_time_micro`` is a Unix epoch microseconds digit string. Older trades
    omit it, so ``match_time`` (seconds) stays the fallback.
    """
    if not isinstance(data, dict):
        return data
    fields = dict(cast(dict[str, object], data))
    micros = fields.pop("match_time_micro", None)
    if micros is None or micros == "":
        return fields
    if isinstance(micros, bool) or not isinstance(micros, int | str) or not str(micros).isdecimal():
        msg = f"invalid epoch-microseconds timestamp: {micros!r}"
        raise ValueError(msg)
    try:
        fields["match_time"] = _UNIX_EPOCH + timedelta(microseconds=int(micros))
    except OverflowError as error:
        msg = f"invalid epoch-microseconds timestamp: {micros!r}"
        raise ValueError(msg) from error
    return fields


def _parse_epoch_seconds_or_ms_timestamp(value: object) -> object:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, bool):
        msg = f"expected epoch timestamp, got bool {value!r}"
        raise ValueError(msg)
    if isinstance(value, int):
        magnitude = value
    elif isinstance(value, str):
        if not value.isdecimal():
            msg = f"invalid epoch timestamp: {value!r}"
            raise ValueError(msg)
        magnitude = int(value)
    else:
        msg = f"expected epoch timestamp, got {type(value).__name__}"
        raise ValueError(msg)
    seconds = magnitude / 1000 if magnitude >= _EPOCH_MS_THRESHOLD else magnitude
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError) as error:
        msg = f"invalid epoch timestamp: {value!r}"
        raise ValueError(msg) from error


def _parse_epoch_or_iso_timestamp(value: object) -> object:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, bool):
        msg = f"expected timestamp, got bool {value!r}"
        raise ValueError(msg)
    if isinstance(value, int):
        magnitude = value
    elif isinstance(value, str):
        if value.isdecimal():
            magnitude = int(value)
        else:
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError as error:
                msg = f"invalid timestamp: {value!r}"
                raise ValueError(msg) from error
            # Assume a naive ISO timestamp is UTC, matching how epoch inputs are
            # parsed (tz=UTC) and the prior account-model behavior.
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    else:
        msg = f"expected epoch or ISO timestamp, got {type(value).__name__}"
        raise ValueError(msg)
    try:
        seconds = magnitude / 1000 if magnitude >= _EPOCH_MS_THRESHOLD else magnitude
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError) as error:
        msg = f"invalid epoch timestamp: {value!r}"
        raise ValueError(msg) from error


def _require_epoch_or_iso_timestamp(value: object) -> object:
    parsed = _parse_epoch_or_iso_timestamp(value)
    if parsed is None:
        msg = f"expected timestamp, got {value!r}"
        raise ValueError(msg)
    return parsed


def _parse_epoch_seconds_timestamp(value: object) -> object:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, bool):
        msg = f"expected epoch-seconds timestamp, got bool {value!r}"
        raise ValueError(msg)
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, str):
        if not value.isdecimal():
            msg = f"invalid epoch-seconds timestamp: {value!r}"
            raise ValueError(msg)
        seconds = int(value)
    else:
        msg = f"expected epoch-seconds timestamp, got {type(value).__name__}"
        raise ValueError(msg)
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError) as error:
        msg = f"invalid epoch-seconds timestamp: {value!r}"
        raise ValueError(msg) from error


def _parse_expiration_timestamp(value: object) -> object:
    if value == 0 or value == "0":
        return None
    return _parse_epoch_seconds_timestamp(value)


__all__ = [
    "_coerce_decimalish",
    "_coerce_optional_decimalish",
    "_parse_epoch_ms_or_iso_timestamp",
    "_parse_epoch_ms_timestamp",
    "_parse_epoch_or_iso_timestamp",
    "_parse_epoch_seconds_or_ms_timestamp",
    "_parse_epoch_seconds_timestamp",
    "_parse_expiration_timestamp",
    "_prefer_match_time_micro",
    "_require_epoch_or_iso_timestamp",
]

"""Validation of directional (module 4) event and condition identifiers."""

import re

_DIRECTIONAL_MODULE_ID = 4
_RESERVED_BITS = ((1 << 64) - 1) << 40
THRESHOLD_FLAG = 0x8000
THRESHOLD_INDEX_MASK = 0x7FFF


def _bucket_count(value: int) -> int:
    """Return the real-bucket count of a 32-byte directional identity, or raise."""
    bucket_count = (value >> 104) & 0xFFFF
    if (
        value >> 248 != _DIRECTIONAL_MODULE_ID
        or value & _RESERVED_BITS
        or not 2 <= bucket_count <= THRESHOLD_INDEX_MASK
    ):
        raise ValueError("Expected a directional event identity")
    return bucket_count


def parse_directional_event_id(event_id: str) -> str:
    """Validate an event ID and normalize bytes29 or zero-padded bytes32 to bytes29."""
    if re.fullmatch(r"0x(?:[0-9a-fA-F]{58}|[0-9a-fA-F]{64})", event_id) is None or (
        len(event_id) == 66 and not event_id.endswith("000000")
    ):
        raise ValueError("Expected a bytes29 or zero-padded bytes32 directional event ID")
    normalized = event_id[:60].lower()
    _bucket_count(int(normalized + "000000", 16))
    return normalized


def parse_directional_condition_id(condition_id: str) -> str:
    """Validate a bucket, Void or threshold condition and normalize it to bytes31."""
    if re.fullmatch(r"0x(?:[0-9a-fA-F]{62}|[0-9a-fA-F]{64})", condition_id) is None or (
        len(condition_id) == 66 and not condition_id.endswith("00")
    ):
        raise ValueError("Expected a bytes31 or zero-padded bytes32 directional condition ID")
    normalized = condition_id[:64].lower()
    value = int(normalized + "00", 16)
    bucket_count = _bucket_count(value)
    descriptor = (value >> 8) & 0xFFFF
    if descriptor & THRESHOLD_FLAG:
        valid = 1 <= descriptor & THRESHOLD_INDEX_MASK < bucket_count
    else:
        valid = descriptor <= bucket_count
    if not valid:
        raise ValueError("Expected a directional bucket, Void or threshold condition ID")
    return normalized


def is_directional_condition_id(condition_id: str) -> bool:
    try:
        parse_directional_condition_id(condition_id)
    except ValueError:
        return False
    return True

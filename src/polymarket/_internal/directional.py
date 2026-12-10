"""Directional (module 4) protocol identities."""

import re
from dataclasses import dataclass

from polymarket.errors import UserInputError
from polymarket.models.types import ConditionId, DirectionalEventId, PositionId

DIRECTIONAL_MODULE_ID = 4
_RESERVED_BITS = ((1 << 64) - 1) << 40
_THRESHOLD_FLAG = 0x8000
_THRESHOLD_INDEX_MASK = 0x7FFF


def _bucket_count(value: int) -> int:
    """Return the real-bucket count of a 32-byte directional identity, or raise."""
    bucket_count = (value >> 104) & 0xFFFF
    if (
        value >> 248 != DIRECTIONAL_MODULE_ID
        or value & _RESERVED_BITS
        or not 2 <= bucket_count <= _THRESHOLD_INDEX_MASK
    ):
        raise UserInputError("Expected a directional event identity")
    return bucket_count


def normalize_directional_event_id(event_id: str) -> DirectionalEventId:
    """Validate an event ID and normalize bytes29 or zero-padded bytes32 to bytes29."""
    if re.fullmatch(r"0x(?:[0-9a-fA-F]{58}|[0-9a-fA-F]{64})", event_id) is None or (
        len(event_id) == 66 and not event_id.endswith("000000")
    ):
        raise UserInputError("Expected a bytes29 or zero-padded bytes32 directional event ID")
    normalized = event_id[:60].lower()
    _bucket_count(int(normalized + "000000", 16))
    return DirectionalEventId(normalized)


def normalize_directional_condition_id(condition_id: str) -> ConditionId:
    """Validate a bucket, Void or threshold condition and normalize it to bytes31."""
    if re.fullmatch(r"0x(?:[0-9a-fA-F]{62}|[0-9a-fA-F]{64})", condition_id) is None or (
        len(condition_id) == 66 and not condition_id.endswith("00")
    ):
        raise UserInputError("Expected a bytes31 or zero-padded bytes32 directional condition ID")
    normalized = condition_id[:64].lower()
    value = int(normalized + "00", 16)
    bucket_count = _bucket_count(value)
    descriptor = (value >> 8) & 0xFFFF
    if descriptor & _THRESHOLD_FLAG:
        valid = 1 <= descriptor & _THRESHOLD_INDEX_MASK < bucket_count
    else:
        valid = descriptor <= bucket_count
    if not valid:
        raise UserInputError("Expected a directional bucket, Void or threshold condition ID")
    return ConditionId(normalized)


def directional_event_id_of(condition_id: ConditionId) -> DirectionalEventId:
    """Return the event containing a normalized bytes31 directional condition."""
    return DirectionalEventId(condition_id[:60])


def is_directional_condition_id(condition_id: str) -> bool:
    try:
        normalize_directional_condition_id(condition_id)
    except UserInputError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class ThresholdPosition:
    event_id: DirectionalEventId
    line: int
    position_id: PositionId


def parse_threshold_position(position_id: str, *, outcome_index: int) -> ThresholdPosition:
    """Parse a decimal ABOVE (outcome 0) or BELOW (outcome 1) threshold position ID."""
    side = "ABOVE" if outcome_index == 0 else "BELOW"
    if re.fullmatch(r"[1-9][0-9]{0,77}", position_id) is None:
        raise UserInputError(f"Expected a decimal {side} threshold position ID")
    value = int(position_id)
    if value >= 1 << 256 or value & 0xFF != outcome_index:
        raise UserInputError(f"Expected a decimal {side} threshold position ID")
    condition_id = normalize_directional_condition_id(f"0x{value:064x}"[:-2])
    descriptor = int(condition_id[-4:], 16)
    if not descriptor & _THRESHOLD_FLAG:
        raise UserInputError(f"Expected a decimal {side} threshold position ID")
    return ThresholdPosition(
        event_id=directional_event_id_of(condition_id),
        line=descriptor & _THRESHOLD_INDEX_MASK,
        position_id=PositionId(position_id),
    )


def derive_outcome_position_id(condition_id: ConditionId, outcome_index: int) -> PositionId:
    """Derive outcome 0 (YES or ABOVE) or 1 (NO or BELOW) of a bytes31 condition."""
    return PositionId(str(int(condition_id + "00", 16) | outcome_index))


def derive_bucket_yes_position_id(event_id: DirectionalEventId, bucket_index: int) -> PositionId:
    return derive_outcome_position_id(ConditionId(f"{event_id}{bucket_index:04x}"), 0)

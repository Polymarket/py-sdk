"""Directional (module 4) protocol identities."""

import re
from dataclasses import dataclass

from polymarket.errors import UserInputError
from polymarket.models._directional import (
    THRESHOLD_FLAG,
    THRESHOLD_INDEX_MASK,
    is_directional_condition_id,
    parse_directional_condition_id,
    parse_directional_event_id,
)
from polymarket.models.types import ConditionId, DirectionalEventId, PositionId


def normalize_directional_event_id(event_id: str) -> DirectionalEventId:
    """Validate an event ID and normalize bytes29 or zero-padded bytes32 to bytes29."""
    try:
        return DirectionalEventId(parse_directional_event_id(event_id))
    except ValueError as error:
        raise UserInputError(str(error)) from error


def normalize_directional_condition_id(condition_id: str) -> ConditionId:
    """Validate a bucket, Void or threshold condition and normalize it to bytes31."""
    try:
        return ConditionId(parse_directional_condition_id(condition_id))
    except ValueError as error:
        raise UserInputError(str(error)) from error


def directional_event_id_of(condition_id: ConditionId) -> DirectionalEventId:
    """Return the event containing a normalized bytes31 directional condition."""
    return DirectionalEventId(condition_id[:60])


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
    if not descriptor & THRESHOLD_FLAG:
        raise UserInputError(f"Expected a decimal {side} threshold position ID")
    return ThresholdPosition(
        event_id=directional_event_id_of(condition_id),
        line=descriptor & THRESHOLD_INDEX_MASK,
        position_id=PositionId(position_id),
    )


def derive_outcome_position_id(condition_id: ConditionId, outcome_index: int) -> PositionId:
    """Derive outcome 0 (YES or ABOVE) or 1 (NO or BELOW) of a bytes31 condition."""
    return PositionId(str(int(condition_id + "00", 16) | outcome_index))


def derive_bucket_yes_position_id(event_id: DirectionalEventId, bucket_index: int) -> PositionId:
    return derive_outcome_position_id(ConditionId(f"{event_id}{bucket_index:04x}"), 0)


__all__ = [
    "ThresholdPosition",
    "derive_bucket_yes_position_id",
    "derive_outcome_position_id",
    "directional_event_id_of",
    "is_directional_condition_id",
    "normalize_directional_condition_id",
    "normalize_directional_event_id",
    "parse_threshold_position",
]

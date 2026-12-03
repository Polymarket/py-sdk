"""Decode and derive directional position identities without network requests."""

import re

from polymarket.errors import UserInputError
from polymarket.models.directional import (
    DecodedDirectionalConditionId,
    DecodedDirectionalEventId,
    DecodedPositionId,
    DirectionalBucketPositions,
    DirectionalBucketSide,
    DirectionalInstrumentKind,
    DirectionalThresholdPositions,
    ThresholdSide,
    ThresholdSideInput,
)
from polymarket.models.types import ConditionId, DirectionalEventId, PositionId

_RESERVED_BITS = ((1 << 64) - 1) << 40


def _validate_identity(value: int) -> int:
    bucket_count = (value >> 104) & 0xFFFF
    if value >> 248 != 4 or value & _RESERVED_BITS or not 2 <= bucket_count <= 0x7FFF:
        raise UserInputError("Expected a directional module-4 identity")
    return bucket_count


def normalize_directional_event_id(event_id: str) -> DirectionalEventId:
    """Validate an event anchor and normalize bytes29 or zero-padded bytes32 to bytes29."""
    if (
        type(event_id) is not str
        or re.fullmatch(r"0x(?:[0-9a-fA-F]{58}|[0-9a-fA-F]{64})", event_id) is None
    ):
        raise UserInputError("Expected a bytes29 or zero-padded bytes32 directional event ID")
    if len(event_id) == 66 and not event_id.endswith("000000"):
        raise UserInputError("Expected a canonical directional event ID")
    normalized = event_id[:60].lower()
    _validate_identity(int(normalized + "000000", 16))
    return DirectionalEventId(normalized)


def decode_directional_event_id(event_id: str) -> DecodedDirectionalEventId:
    """Read the real-bucket capacity of a directional event."""
    event = normalize_directional_event_id(event_id)
    return DecodedDirectionalEventId(bucket_count=_validate_identity(int(event + "000000", 16)))


def normalize_directional_condition_id(condition_id: str) -> ConditionId:
    """Validate a bucket, Void or line condition and normalize it to bytes31."""
    if (
        type(condition_id) is not str
        or re.fullmatch(r"0x(?:[0-9a-fA-F]{62}|[0-9a-fA-F]{64})", condition_id) is None
    ):
        raise UserInputError("Expected a bytes31 or zero-padded bytes32 directional condition ID")
    if len(condition_id) == 66 and not condition_id.endswith("00"):
        raise UserInputError("Expected a canonical directional condition ID")
    normalized = condition_id[:64].lower()
    value = int(normalized + "00", 16)
    buckets = _validate_identity(value)
    descriptor = (value >> 8) & 0xFFFF
    valid = 1 <= (descriptor & 0x7FFF) < buckets if descriptor & 0x8000 else descriptor <= buckets
    if not valid:
        raise UserInputError("Expected a valid directional bucket, Void or line descriptor")
    return ConditionId(normalized)


def decode_directional_condition_id(condition_id: str) -> DecodedDirectionalConditionId:
    """Read a directional condition's event, capacity and encoded descriptor."""
    condition = normalize_directional_condition_id(condition_id)
    value = int(condition + "00", 16)
    return DecodedDirectionalConditionId(
        event_id=DirectionalEventId(condition[:60]),
        bucket_count=_validate_identity(value),
        condition_index=(value >> 8) & 0xFFFF,
    )


def decode_position_id(position_id: str) -> DecodedPositionId:
    """Decode a decimal directional ID into its instrument and economic side.

    Raises UserInputError for non-directional or noncanonical uint256 IDs.
    """
    if type(position_id) is not str or re.fullmatch(r"(?:0|[1-9][0-9]{0,77})", position_id) is None:
        raise UserInputError("Expected a decimal uint256 directional position ID")
    value = int(position_id)
    if value >= 1 << 256 or value & 0xFF not in (0, 1):
        raise UserInputError("Expected a directional YES/NO position ID")
    condition_id = normalize_directional_condition_id(f"0x{value:064x}"[:-2])
    condition = decode_directional_condition_id(condition_id)
    descriptor = condition.condition_index
    if descriptor & 0x8000:
        return DecodedPositionId(
            event_id=condition.event_id,
            condition_id=condition_id,
            bucket_count=condition.bucket_count,
            kind=DirectionalInstrumentKind.LINE,
            index=descriptor & 0x7FFF,
            side=ThresholdSide.ABOVE if value & 0xFF == 0 else ThresholdSide.BELOW,
        )
    return DecodedPositionId(
        event_id=condition.event_id,
        condition_id=condition_id,
        bucket_count=condition.bucket_count,
        kind=DirectionalInstrumentKind.VOID
        if descriptor == condition.bucket_count
        else DirectionalInstrumentKind.BUCKET,
        index=descriptor,
        side=DirectionalBucketSide.YES if value & 0xFF == 0 else DirectionalBucketSide.NO,
    )


def derive_bucket_condition_id(event_id: str, bucket_index: int) -> ConditionId:
    """Derive a bucket condition; the index equal to capacity identifies Void."""
    event = normalize_directional_event_id(event_id)
    count = decode_directional_event_id(event).bucket_count
    if type(bucket_index) is not int or not 0 <= bucket_index <= count:
        raise UserInputError("bucket_index must be a real bucket index or the Void index")
    return ConditionId(f"{event}{bucket_index:04x}")


def derive_threshold_condition_id(event_id: str, line: int) -> ConditionId:
    """Derive a condition for an ordinal boundary between adjacent real buckets."""
    event = normalize_directional_event_id(event_id)
    count = decode_directional_event_id(event).bucket_count
    if type(line) is not int or not 1 <= line < count:
        raise UserInputError("line must be an ordinal boundary below the real-bucket count")
    return ConditionId(f"{event}{0x8000 | line:04x}")


def derive_outcome_position_id(condition_id: str, outcome_index: int) -> PositionId:
    """Derive YES/ABOVE (0) or NO/BELOW (1) for a directional condition."""
    condition = normalize_directional_condition_id(condition_id)
    if type(outcome_index) is not int or outcome_index not in (0, 1):
        raise UserInputError("outcome_index must be 0 or 1")
    return PositionId(str(int(condition + "00", 16) | outcome_index))


def derive_directional_bucket_positions(
    event_id: str, bucket_index: int
) -> DirectionalBucketPositions:
    """Derive a bucket's complementary position IDs, including Void at capacity."""
    condition = derive_bucket_condition_id(event_id, bucket_index)
    return DirectionalBucketPositions(
        condition_id=condition,
        yes_position_id=derive_outcome_position_id(condition, 0),
        no_position_id=derive_outcome_position_id(condition, 1),
    )


def derive_directional_threshold_positions(
    event_id: str, line: int
) -> DirectionalThresholdPositions:
    """Derive ABOVE and BELOW positions for an ordinal threshold line."""
    condition = derive_threshold_condition_id(event_id, line)
    return DirectionalThresholdPositions(
        condition_id=condition,
        above_position_id=derive_outcome_position_id(condition, 0),
        below_position_id=derive_outcome_position_id(condition, 1),
    )


__all__ = [
    "decode_position_id",
    "derive_directional_bucket_positions",
    "derive_directional_threshold_positions",
    "ThresholdSide",
    "ThresholdSideInput",
    "normalize_directional_event_id",
    "normalize_directional_condition_id",
    "decode_directional_event_id",
    "decode_directional_condition_id",
    "derive_bucket_condition_id",
    "derive_threshold_condition_id",
    "derive_outcome_position_id",
]

"""Directional position identities."""

from enum import StrEnum
from typing import Literal, TypeAlias

from polymarket.models.base import BaseModel
from polymarket.models.types import ConditionId, DirectionalEventId, PositionId


class DirectionalInstrumentKind(StrEnum):
    """The kind of instrument a directional position represents."""

    LINE = "line"
    BUCKET = "bucket"
    VOID = "void"


class DirectionalBucketSide(StrEnum):
    """The side of a real bucket or Void position."""

    YES = "yes"
    NO = "no"


class ThresholdSide(StrEnum):
    ABOVE = "above"
    BELOW = "below"


ThresholdSideInput: TypeAlias = Literal["above", "below"] | ThresholdSide


class DecodedDirectionalEventId(BaseModel):
    """The real-bucket capacity encoded in a directional event."""

    bucket_count: int


class DecodedDirectionalConditionId(DecodedDirectionalEventId):
    event_id: DirectionalEventId
    condition_index: int


class DecodedPositionId(BaseModel):
    """One directional instrument; indices are ordinals, not scalar values."""

    module_id: Literal[4] = 4
    event_id: DirectionalEventId
    condition_id: ConditionId
    bucket_count: int
    kind: DirectionalInstrumentKind
    index: int
    side: ThresholdSide | DirectionalBucketSide


class DirectionalBucketPositions(BaseModel):
    """Complementary positions for one real bucket or Void."""

    condition_id: ConditionId
    yes_position_id: PositionId
    no_position_id: PositionId


class DirectionalThresholdPositions(BaseModel):
    """Complementary ABOVE and BELOW positions for one ordinal line."""

    condition_id: ConditionId
    above_position_id: PositionId
    below_position_id: PositionId

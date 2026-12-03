"""Directional protocol identity parity vectors."""

import pytest

from polymarket import DirectionalBucketSide, DirectionalInstrumentKind
from polymarket._internal.protocol import decode_v2_outcome_position_id
from polymarket.directional import (
    decode_position_id,
    derive_directional_bucket_positions,
    derive_directional_threshold_positions,
    normalize_directional_condition_id,
    normalize_directional_event_id,
)
from polymarket.errors import UserInputError
from polymarket.models.types import to_market_condition_id

EVENT = "0x0400112233445566778899aabbccddeeff000400000000000000000000"


def test_threshold_bucket_and_void_round_trip() -> None:
    threshold = derive_directional_threshold_positions(EVENT, 2)
    assert threshold.condition_id == EVENT + "8002"
    above = decode_position_id(threshold.above_position_id)
    below = decode_position_id(threshold.below_position_id)
    assert (above.module_id, above.event_id, above.bucket_count) == (4, EVENT, 4)
    assert (above.kind, above.index, above.side) == ("line", 2, "above")
    assert (below.kind, below.index, below.side) == ("line", 2, "below")
    assert int(threshold.below_position_id) == int(threshold.above_position_id) + 1
    assert above.condition_id == threshold.condition_id
    for index in range(5):
        bucket = derive_directional_bucket_positions(EVENT, index)
        yes = decode_position_id(bucket.yes_position_id)
        no = decode_position_id(bucket.no_position_id)
        kind = DirectionalInstrumentKind.VOID if index == 4 else DirectionalInstrumentKind.BUCKET
        assert yes.kind is kind
        assert (yes.index, yes.side, no.side) == (index, "yes", "no")
        assert yes.side is DirectionalBucketSide.YES
        assert no.side is DirectionalBucketSide.NO
        assert yes.event_id == no.event_id == EVENT


def test_padded_protocol_identity_and_structured_market_filter_compatibility() -> None:
    event = "0x" + EVENT[2:].upper()
    assert normalize_directional_event_id(event + "000000") == EVENT
    condition = derive_directional_threshold_positions(EVENT, 1).condition_id
    assert normalize_directional_condition_id(condition + "00") == condition
    assert to_market_condition_id(condition) == condition + "00"
    position = derive_directional_threshold_positions(EVENT, 1).below_position_id
    assert decode_v2_outcome_position_id(position).condition_id == condition


@pytest.mark.parametrize(
    "value", ["123", "0x" + "00" * 29, EVENT + "000001", EVENT.replace("0004", "0001")]
)
def test_rejects_non_directional_event_anchors(value: str) -> None:
    with pytest.raises(UserInputError):
        normalize_directional_event_id(value)


@pytest.mark.parametrize("index", [-1, 5, True, 1.5])
def test_rejects_invalid_bucket_indices(index: int) -> None:
    with pytest.raises(UserInputError):
        derive_directional_bucket_positions(EVENT, index)


@pytest.mark.parametrize("line", [0, 4, -1, True, 1.5])
def test_rejects_invalid_threshold_lines(line: int) -> None:
    with pytest.raises(UserInputError):
        derive_directional_threshold_positions(EVENT, line)


@pytest.mark.parametrize("position", ["0", "-1", "+1", "01", " 1", "0x04", str(1 << 256)])
def test_rejects_noncanonical_directional_position_ids(position: str) -> None:
    with pytest.raises(UserInputError):
        decode_position_id(position)


def test_rejects_invalid_reserved_bits_descriptors_and_outcomes() -> None:
    base = int(EVENT + "000000", 16)
    for value in (
        base | (1 << 40),
        base | (5 << 8),
        base | (0x8000 << 8),
        base | (0x8004 << 8),
        base | 2,
    ):
        with pytest.raises(UserInputError):
            decode_position_id(str(value))
        with pytest.raises(UserInputError):
            decode_v2_outcome_position_id(str(value))


def test_hex_identity_rejects_non_ascii_digits() -> None:
    unicode_event = "0x0\u0664" + EVENT[4:]
    with pytest.raises(UserInputError):
        normalize_directional_event_id(unicode_event)
    with pytest.raises(UserInputError):
        normalize_directional_condition_id(unicode_event + "8001")

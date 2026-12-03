"""Derive and inspect directional position IDs without credentials."""

from polymarket import (
    decode_position_id,
    derive_directional_bucket_positions,
    derive_directional_threshold_positions,
)

_EVENT_ID = "0x0400112233445566778899aabbccddeeff000400000000000000000102"


def main() -> None:
    low = derive_directional_threshold_positions(_EVENT_ID, line=1)
    high = derive_directional_threshold_positions(_EVENT_ID, line=3)
    middle = derive_directional_bucket_positions(_EVENT_ID, bucket_index=1)
    print(decode_position_id(low.above_position_id))
    print(decode_position_id(high.below_position_id))
    print(decode_position_id(middle.yes_position_id))


if __name__ == "__main__":
    main()

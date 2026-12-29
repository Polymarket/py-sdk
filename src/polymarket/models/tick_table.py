import re
from decimal import Decimal
from itertools import pairwise
from typing import Self

from pydantic import field_validator, model_validator

from polymarket.models.base import BaseModel

_ONE = Decimal(1)
_MAX_RANGES = 8
_PRICE_PATTERN = re.compile(r"[0-9]+(\.[0-9]{1,6})?")


class TickRange(BaseModel):
    """Price step for the prices from ``start`` (inclusive) to ``end`` (exclusive)."""

    start: Decimal
    end: Decimal
    increment: Decimal

    @field_validator("start", "end", "increment", mode="before")
    @classmethod
    def _parse_price(cls, value: object) -> Decimal:
        text = f"{value:f}" if isinstance(value, Decimal) else value
        if not isinstance(text, str) or not _PRICE_PATTERN.fullmatch(text):
            raise ValueError(f"expected a decimal with at most 6 decimal places, got {value!r}")
        return Decimal(text)


class TickTable(BaseModel):
    """Fixed price steps of a market.

    The ranges are in ascending order and cover every price from 0 to 1.
    """

    ranges: tuple[TickRange, ...]

    @model_validator(mode="after")
    def _validate_ranges(self) -> Self:
        ranges = self.ranges
        if not 1 <= len(ranges) <= _MAX_RANGES:
            raise ValueError(f"a tick table must have 1 to {_MAX_RANGES} ranges")
        if ranges[0].start != 0 or ranges[-1].end != _ONE:
            raise ValueError("tick ranges must cover 0 to 1")
        for current in ranges:
            if current.start >= current.end:
                raise ValueError("tick ranges must be in order without gaps or overlaps")
            if current.increment == 0 or _ONE % current.increment != 0:
                raise ValueError("every tick increment must divide 1")
            if current.start % current.increment != 0 or current.end % current.increment != 0:
                raise ValueError("tick range edges must be multiples of the increments beside them")
        for current, following in pairwise(ranges):
            if following.start != current.end:
                raise ValueError("tick ranges must be in order without gaps or overlaps")
            if following.increment == current.increment:
                raise ValueError("neighbouring tick ranges must have different increments")
        for current, mirror in zip(ranges, reversed(ranges), strict=True):
            if (
                mirror.start != _ONE - current.end
                or mirror.end != _ONE - current.start
                or mirror.increment != current.increment
            ):
                raise ValueError("tick ranges must be symmetric around 0.5")
        for smaller, larger in pairwise(sorted(item.increment for item in ranges)):
            if larger % smaller != 0:
                raise ValueError("tick increments must divide one another")
        return self


def find_tick_range(price: Decimal, table: TickTable) -> TickRange:
    return next(item for item in table.ranges if price < item.end)


def parse_tick_table(data: object) -> TickTable | None:
    return None if data is None else TickTable.parse_response(data)


__all__ = ["TickRange", "TickTable", "find_tick_range", "parse_tick_table"]

"""Helpers for working with the prices a market accepts."""

from decimal import Decimal

from pydantic import ValidationError

from polymarket._internal.actions.orders._numeric import coerce_decimal
from polymarket.errors import UserInputError
from polymarket.models.tick_table import TickRange, TickTable, find_tick_range
from polymarket.models.types import OrderSide


def get_tick_table(
    *, tick_size: Decimal | int | float | str, tick_table: TickTable | None = None
) -> TickTable:
    """Return the price steps of a market.

    A market without a tick table gets one range with its tick size. Raises
    :class:`UserInputError` when the tick size is invalid.
    """
    if tick_table is not None:
        return tick_table
    increment = coerce_decimal("tick_size", tick_size)
    try:
        return TickTable(ranges=(TickRange(start=Decimal(0), end=Decimal(1), increment=increment),))
    except ValidationError as error:
        raise UserInputError(f"tick_size {tick_size} is not a valid tick size.") from error


def is_valid_price(price: Decimal | int | float | str, table: TickTable) -> bool:
    """Whether a limit order can use this price.

    A valid price is above 0, below 1, and a multiple of the increment of its range.
    """
    try:
        value = coerce_decimal("price", price)
    except UserInputError:
        return False
    return 0 < value < 1 and value % find_tick_range(value, table).increment == 0


def round_to_valid_price(
    price: Decimal | int | float | str, table: TickTable, *, side: OrderSide
) -> Decimal | None:
    """Round a price to a valid one that is never worse for the trader.

    Rounds down for ``"BUY"`` and up for ``"SELL"``. Returns ``None`` when there is
    no valid price on that side.
    """
    if side not in ("BUY", "SELL"):
        raise UserInputError(f"side must be 'BUY' or 'SELL', got {side!r}.")
    value = coerce_decimal("price", price)
    if is_valid_price(value, table):
        return value.normalize()
    return prev_tick(value, table) if side == "BUY" else next_tick(value, table)


def next_tick(price: Decimal | int | float | str, table: TickTable) -> Decimal | None:
    """Return the lowest valid price above this one, or ``None`` when there is none."""
    value = max(coerce_decimal("price", price), Decimal(0))
    if value >= 1:
        return None
    increment = find_tick_range(value, table).increment
    result = (value // increment + 1) * increment
    return result.normalize() if result < 1 else None


def prev_tick(price: Decimal | int | float | str, table: TickTable) -> Decimal | None:
    """Return the highest valid price below this one, or ``None`` when there is none."""
    value = min(coerce_decimal("price", price), Decimal(1))
    if value <= 0:
        return None
    # at a range edge the step down belongs to the lower range
    increment = next(item.increment for item in table.ranges if value <= item.end)
    steps = value // increment
    if value % increment == 0:
        steps -= 1
    return (steps * increment).normalize() if steps > 0 else None


__all__ = [
    "get_tick_table",
    "is_valid_price",
    "next_tick",
    "prev_tick",
    "round_to_valid_price",
]

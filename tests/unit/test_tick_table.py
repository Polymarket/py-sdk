from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest

from polymarket import (
    TickTable,
    get_tick_table,
    is_valid_price,
    next_tick,
    prev_tick,
    round_to_valid_price,
)
from polymarket._internal.actions.orders.context import validate_price_on_tick_table
from polymarket.errors import UnexpectedResponseError, UserInputError
from polymarket.models.clob.market_events import (
    MarketTickSizeChangeEvent,
    NewMarketEvent,
    parse_market_event,
)
from polymarket.models.gamma.market import Market

_Range = tuple[str, str, str]


def _payload(ranges: list[_Range]) -> dict[str, Any]:
    return {
        "ranges": [
            {"start": start, "end": end, "increment": increment} for start, end, increment in ranges
        ]
    }


_TAPERED_10_90 = _payload([("0", "0.1", "0.001"), ("0.1", "0.9", "0.01"), ("0.9", "1", "0.001")])
_TAPERED_4_96 = _payload([("0", "0.04", "0.001"), ("0.04", "0.96", "0.01"), ("0.96", "1", "0.001")])

# The TypeScript SDK runs the same cases in packages/client/src/tick-table.test.ts.
_TABLES = {
    "tapered_10_90": TickTable.parse_response(_TAPERED_10_90),
    "tapered_4_96": TickTable.parse_response(_TAPERED_4_96),
    "one_range": TickTable.parse_response(_payload([("0", "1", "0.001")])),
    "flat_0_01": get_tick_table(tick_size=0.01),
    "flat_0_0025": get_tick_table(tick_size="0.0025"),
}

# table, price, valid, previous, next, rounded for a buy, rounded for a sell
_CASES: list[tuple[str, str, bool, str | None, str | None, str | None, str | None]] = [
    ("tapered_10_90", "0", False, None, "0.001", None, "0.001"),
    ("tapered_10_90", "0.0005", False, None, "0.001", None, "0.001"),
    ("tapered_10_90", "0.001", True, None, "0.002", "0.001", "0.001"),
    ("tapered_10_90", "0.053", True, "0.052", "0.054", "0.053", "0.053"),
    ("tapered_10_90", "0.0535", False, "0.053", "0.054", "0.053", "0.054"),
    ("tapered_10_90", "0.099", True, "0.098", "0.1", "0.099", "0.099"),
    ("tapered_10_90", "0.0995", False, "0.099", "0.1", "0.099", "0.1"),
    ("tapered_10_90", "0.1", True, "0.099", "0.11", "0.1", "0.1"),
    ("tapered_10_90", "0.101", False, "0.1", "0.11", "0.1", "0.11"),
    ("tapered_10_90", "0.52", True, "0.51", "0.53", "0.52", "0.52"),
    ("tapered_10_90", "0.523", False, "0.52", "0.53", "0.52", "0.53"),
    ("tapered_10_90", "0.5200001", False, "0.52", "0.53", "0.52", "0.53"),
    ("tapered_10_90", "0.89", True, "0.88", "0.9", "0.89", "0.89"),
    ("tapered_10_90", "0.899", False, "0.89", "0.9", "0.89", "0.9"),
    ("tapered_10_90", "0.9", True, "0.89", "0.901", "0.9", "0.9"),
    ("tapered_10_90", "0.947", True, "0.946", "0.948", "0.947", "0.947"),
    ("tapered_10_90", "0.999", True, "0.998", None, "0.999", "0.999"),
    ("tapered_10_90", "0.9995", False, "0.999", None, "0.999", None),
    ("tapered_10_90", "1", False, "0.999", None, "0.999", None),
    ("tapered_10_90", "1.5", False, "0.999", None, "0.999", None),
    ("tapered_10_90", "-0.1", False, None, "0.001", None, "0.001"),
    ("tapered_4_96", "0.039", True, "0.038", "0.04", "0.039", "0.039"),
    ("tapered_4_96", "0.04", True, "0.039", "0.05", "0.04", "0.04"),
    ("tapered_4_96", "0.053", False, "0.05", "0.06", "0.05", "0.06"),
    ("tapered_4_96", "0.95", True, "0.94", "0.96", "0.95", "0.95"),
    ("tapered_4_96", "0.959", False, "0.95", "0.96", "0.95", "0.96"),
    ("tapered_4_96", "0.96", True, "0.95", "0.961", "0.96", "0.96"),
    ("one_range", "0.001", True, None, "0.002", "0.001", "0.001"),
    ("one_range", "0.1", True, "0.099", "0.101", "0.1", "0.1"),
    ("one_range", "0.523", True, "0.522", "0.524", "0.523", "0.523"),
    ("one_range", "0.5235", False, "0.523", "0.524", "0.523", "0.524"),
    ("one_range", "0.999", True, "0.998", None, "0.999", "0.999"),
    ("flat_0_01", "0.01", True, None, "0.02", "0.01", "0.01"),
    ("flat_0_01", "0.055", False, "0.05", "0.06", "0.05", "0.06"),
    ("flat_0_01", "0.1", True, "0.09", "0.11", "0.1", "0.1"),
    ("flat_0_01", "0.99", True, "0.98", None, "0.99", "0.99"),
    ("flat_0_0025", "0.0025", True, None, "0.005", "0.0025", "0.0025"),
    ("flat_0_0025", "0.501", False, "0.5", "0.5025", "0.5", "0.5025"),
]


@pytest.mark.parametrize(("name", "price", "valid", "prev", "following", "buy", "sell"), _CASES)
def test_tick_table_helpers(
    name: str,
    price: str,
    valid: bool,
    prev: str | None,
    following: str | None,
    buy: str | None,
    sell: str | None,
) -> None:
    table = _TABLES[name]
    for value in (price, float(price), Decimal(price)):
        assert is_valid_price(value, table) is valid
        assert _text(prev_tick(value, table)) == prev
        assert _text(next_tick(value, table)) == following
        assert _text(round_to_valid_price(value, table, side="BUY")) == buy
        assert _text(round_to_valid_price(value, table, side="SELL")) == sell


@pytest.mark.parametrize(
    ("name", "count"),
    [("tapered_10_90", 279), ("tapered_4_96", 171), ("one_range", 999), ("flat_0_01", 99)],
)
def test_walking_up_and_down_visits_the_same_valid_prices(name: str, count: int) -> None:
    table = _TABLES[name]
    up = _walk(lambda price: next_tick(price, table), Decimal(0))
    down = _walk(lambda price: prev_tick(price, table), Decimal(1))
    assert len(up) == count
    assert down[::-1] == up
    assert all(is_valid_price(price, table) for price in up)


@pytest.mark.parametrize("price", ["", "abc", "NaN", float("inf"), True])
def test_price_that_is_not_a_number_is_invalid(price: str | float) -> None:
    table = _TABLES["tapered_10_90"]
    assert is_valid_price(price, table) is False
    with pytest.raises(UserInputError):
        next_tick(price, table)


@pytest.mark.parametrize("tick_size", [0, 0.3, -0.01, "abc"])
def test_get_tick_table_rejects_invalid_tick_sizes(tick_size: float | str) -> None:
    with pytest.raises(UserInputError):
        get_tick_table(tick_size=tick_size)


def test_get_tick_table_prefers_the_market_table() -> None:
    table = _TABLES["tapered_10_90"]
    assert get_tick_table(tick_size="0.001", tick_table=table) == table


@pytest.mark.parametrize(
    "ranges",
    [
        pytest.param([], id="no-ranges"),
        pytest.param(
            [
                ("0", "0.1", "0.01"),
                ("0.1", "0.2", "0.02"),
                ("0.2", "0.3", "0.01"),
                ("0.3", "0.4", "0.02"),
                ("0.4", "0.6", "0.01"),
                ("0.6", "0.7", "0.02"),
                ("0.7", "0.8", "0.01"),
                ("0.8", "0.9", "0.02"),
                ("0.9", "1", "0.01"),
            ],
            id="nine-ranges",
        ),
        pytest.param([("0.1", "1", "0.01")], id="a-start-above-0"),
        pytest.param([("0", "0.9", "0.01")], id="an-end-below-1"),
        pytest.param(
            [("0", "0.1", "0.001"), ("0.2", "0.8", "0.01"), ("0.9", "1", "0.001")], id="a-gap"
        ),
        pytest.param(
            [("0", "0.2", "0.001"), ("0.1", "0.9", "0.01"), ("0.8", "1", "0.001")], id="an-overlap"
        ),
        pytest.param(
            [("0.9", "1", "0.001"), ("0.1", "0.9", "0.01"), ("0", "0.1", "0.001")],
            id="ranges-out-of-order",
        ),
        pytest.param([("0", "1", "0")], id="a-zero-increment"),
        pytest.param([("0", "1", "0.03")], id="an-increment-that-does-not-divide-1"),
        pytest.param(
            [("0", "0.105", "0.001"), ("0.105", "0.895", "0.01"), ("0.895", "1", "0.001")],
            id="an-edge-off-the-neighbouring-increment",
        ),
        pytest.param(
            [("0", "0.1", "0.02"), ("0.1", "0.9", "0.05"), ("0.9", "1", "0.02")],
            id="increments-that-do-not-nest",
        ),
        pytest.param(
            [("0", "0.5", "0.01"), ("0.5", "1", "0.01")], id="equal-neighbouring-increments"
        ),
        pytest.param([("0", "0.1", "0.001"), ("0.1", "1", "0.01")], id="an-asymmetric-table"),
        pytest.param([("0", "1", "-0.01")], id="a-negative-increment"),
        pytest.param([("0", "1", "abc")], id="text-that-is-not-a-decimal"),
        pytest.param([("0", "1", "0.0000001")], id="more-than-six-decimals"),
    ],
)
def test_invalid_tick_tables_are_rejected(ranges: list[_Range]) -> None:
    with pytest.raises(UnexpectedResponseError):
        TickTable.parse_response(_payload(ranges))


def test_order_validation_accepts_exactly_the_valid_prices() -> None:
    for name, price, valid, *_ in _CASES:
        if valid:
            validated = validate_price_on_tick_table(Decimal(price), _TABLES[name], "price")
            assert validated == Decimal(price)
        else:
            with pytest.raises(UserInputError):
                validate_price_on_tick_table(Decimal(price), _TABLES[name], "price")


def test_market_data_exposes_the_table() -> None:
    table = _TABLES["tapered_10_90"]
    assert _parse_everywhere({"tick_table": _TAPERED_10_90, "tickTable": _TAPERED_10_90}) == [
        table,
        table,
        table,
    ]


@pytest.mark.parametrize("fields", [{}, {"tick_table": None, "tickTable": None}])
def test_market_data_accepts_a_missing_or_null_table(fields: dict[str, None]) -> None:
    assert _parse_everywhere(fields) == [None, None, None]


def _parse_everywhere(fields: dict[str, Any]) -> list[TickTable | None]:
    condition_id = "0x" + "11" * 32
    market = Market.parse_response(
        {"id": "1", "outcomes": '["Yes", "No"]', "orderPriceMinTickSize": 0.001, **fields}
    )
    change = parse_market_event(
        {
            "event_type": "tick_size_change",
            "market": condition_id,
            "asset_id": "123",
            "old_tick_size": "0.001",
            "new_tick_size": "0.001",
            **fields,
        }
    )
    created = parse_market_event(
        {
            "event_type": "new_market",
            "id": "1",
            "market": condition_id,
            "order_price_min_tick_size": "0.001",
            **fields,
        }
    )
    assert isinstance(change, MarketTickSizeChangeEvent)
    assert isinstance(created, NewMarketEvent)
    return [market.trading.tick_table, change.payload.tick_table, created.payload.tick_table]


def _text(price: Decimal | None) -> str | None:
    return None if price is None else str(price)


def _walk(step: Callable[[Decimal], Decimal | None], start: Decimal) -> list[Decimal]:
    prices: list[Decimal] = []
    price = step(start)
    while price is not None:
        prices.append(price)
        price = step(price)
    return prices

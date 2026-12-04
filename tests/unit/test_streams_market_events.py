import inspect
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, get_args, get_origin, get_type_hints

import pytest
from pydantic import ValidationError

from polymarket.models.clob.market_events import (
    MarketBestBidAskEvent,
    MarketBestBidAskPayload,
    MarketBookEvent,
    MarketBookPayload,
    MarketEvent,
    MarketLastTradePriceEvent,
    MarketLastTradePricePayload,
    MarketPriceChangeEvent,
    MarketResolvedEvent,
    MarketTickSizeChangeEvent,
    NewMarketEvent,
    OrderBookSequence,
    OrderBookUpdateAction,
    PriceChange,
    check_order_book_update,
    parse_market_event,
)
from polymarket.models.clob.order_book import OrderBook

_BOOK: dict[str, Any] = {
    "event_type": "book",
    "market": "0xmarket",
    "asset_id": "token-a",
    "bids": [{"price": "0.49", "size": "100"}],
    "asks": [{"price": "0.51", "size": "100"}],
    "hash": None,
    "timestamp": "1710000000000",
}

_PRICE_CHANGE: dict[str, Any] = {
    "event_type": "price_change",
    "market": "0xmarket",
    "price_changes": [
        {
            "asset_id": "token-a",
            "price": "0.50",
            "size": "10",
            "side": "BUY",
            "best_bid": "0.49",
            "best_ask": "0.51",
        }
    ],
    "timestamp": "1710000000000",
}

_LAST_TRADE: dict[str, Any] = {
    "event_type": "last_trade_price",
    "market": "0xmarket",
    "asset_id": "token-a",
    "price": "0.50",
    "size": "5",
    "side": "SELL",
    "fee_rate_bps": "0.05",
    "timestamp": "1710000000000",
    "transaction_hash": "0xhash",
}

_TICK: dict[str, Any] = {
    "event_type": "tick_size_change",
    "market": "0xmarket",
    "asset_id": "token-a",
    "old_tick_size": "0.01",
    "new_tick_size": "0.001",
    "timestamp": "1710000000000",
}

_BBA: dict[str, Any] = {
    "event_type": "best_bid_ask",
    "market": "0xmarket",
    "asset_id": "token-a",
    "best_bid": "0.49",
    "best_ask": "0.51",
    "spread": "0.02",
    "timestamp": "1710000000000",
}

_NEW_MARKET: dict[str, Any] = {
    "event_type": "new_market",
    "id": "evt-1",
    "market": "0xmarket",
    "condition_id": "0x" + "11" * 32,
    "question": "Will X happen?",
    "assets_ids": ["token-a", "token-b"],
    "active": True,
    "timestamp": "1710000000000",
}

_RESOLVED: dict[str, Any] = {
    "event_type": "market_resolved",
    "id": "evt-1",
    "market": "0xmarket",
    "assets_ids": ["token-a", "token-b"],
    "winning_asset_id": "token-a",
    "winning_outcome": "Yes",
    "timestamp": "1710000000000",
}


def test_event_envelope_has_topic_and_event_type_at_top_level() -> None:
    event = parse_market_event(_BOOK)
    assert event.topic == "market"
    assert event.type == "book"
    assert event.payload is not None


@pytest.mark.parametrize(
    ("wire", "expected_event_type"),
    [
        (_BOOK, "book"),
        (_PRICE_CHANGE, "price_change"),
        (_LAST_TRADE, "last_trade_price"),
        (_TICK, "tick_size_change"),
        (_BBA, "best_bid_ask"),
        (_NEW_MARKET, "new_market"),
        (_RESOLVED, "market_resolved"),
    ],
)
def test_every_variant_has_uniform_envelope_shape(
    wire: dict[str, Any], expected_event_type: str
) -> None:
    event = parse_market_event(wire)
    assert event.topic == "market"
    assert event.type == expected_event_type
    assert event.payload is not None


def test_envelope_roundtrip_through_model_dump_and_validate() -> None:
    original = parse_market_event(_BOOK)
    dumped = original.model_dump()
    restored = parse_market_event(dumped)
    assert restored.topic == original.topic
    assert restored.type == original.type
    assert restored.payload.market == original.payload.market  # type: ignore[union-attr]


def test_book_event_parses_with_asset_id_aliased_to_token_id() -> None:
    event = parse_market_event(_BOOK)
    assert isinstance(event, MarketBookEvent)
    assert event.payload.token_id == "token-a"
    assert event.payload.market == "0xmarket"
    assert len(event.payload.bids) == 1


def test_price_change_event_parses_nested_changes() -> None:
    event = parse_market_event(_PRICE_CHANGE)
    assert isinstance(event, MarketPriceChangeEvent)
    assert len(event.payload.price_changes) == 1
    assert event.payload.price_changes[0].token_id == "token-a"
    assert event.payload.price_changes[0].side == "BUY"


_EPOCH = "6f9619ff-8b86-4d01-b42d-00c04fc964ff"


def test_book_and_price_change_events_expose_the_book_sequence() -> None:
    book = parse_market_event(
        {**_BOOK, "hash": "", "publisher_epoch": _EPOCH, "level_mutation_seq": "7"}
    )
    change = parse_market_event(
        {
            **_PRICE_CHANGE,
            "price_changes": [
                {
                    **_PRICE_CHANGE["price_changes"][0],
                    "hash": "",
                    "publisher_epoch": _EPOCH,
                    "level_mutation_seq": "8",
                }
            ],
        }
    )

    assert isinstance(book, MarketBookEvent)
    assert isinstance(change, MarketPriceChangeEvent)
    assert book.payload.sequence == OrderBookSequence(epoch=_EPOCH, value=7)
    assert change.payload.price_changes[0].sequence == OrderBookSequence(epoch=_EPOCH, value=8)


@pytest.mark.parametrize("wire_hash", ["", None], ids=("empty", "null"))
def test_book_and_price_change_events_normalize_a_missing_hash_to_none(
    wire_hash: str | None,
) -> None:
    book = parse_market_event({**_BOOK, "hash": wire_hash})
    change = parse_market_event(
        {
            **_PRICE_CHANGE,
            "price_changes": [{**_PRICE_CHANGE["price_changes"][0], "hash": wire_hash}],
        }
    )

    assert isinstance(book, MarketBookEvent)
    assert isinstance(change, MarketPriceChangeEvent)
    assert book.payload.hash is None
    assert change.payload.price_changes[0].hash is None


def test_order_book_hash_is_optional() -> None:
    wire: dict[str, Any] = {
        "market": "0xmarket",
        "asset_id": "1",
        "bids": [],
        "asks": [],
        "min_order_size": "5",
        "tick_size": "0.01",
        "neg_risk": False,
    }

    assert OrderBook.model_validate(wire).hash is None
    assert OrderBook.model_validate({**wire, "hash": ""}).hash is None
    assert OrderBook.model_validate({**wire, "hash": "a" * 40}).hash == "a" * 40


def test_book_sequence_reads_the_rust_feed_shape() -> None:
    # Shape of a book frame on the Rust subscriptions feed, captured on preprod 2026-12-02.
    book = parse_market_event(
        {
            **_BOOK,
            "domain": 80002,
            "engine_completed_at_ns": 1796200210185156489,
            "event_index": 0,
            "item_index": 0,
            "level_mutation_seq": 4,
            "publisher_epoch": _EPOCH,
            "sequence": 8484659824,
        }
    )

    assert isinstance(book, MarketBookEvent)
    assert book.payload.sequence == OrderBookSequence(epoch=_EPOCH, value=4)


def test_book_sequence_ignores_a_feed_counter_without_epoch() -> None:
    book = parse_market_event({**_BOOK, "sequence": 8484659824})

    assert isinstance(book, MarketBookEvent)
    assert book.payload.sequence is None


def test_price_change_sequence_reads_a_json_integer() -> None:
    change = parse_market_event(
        {
            **_PRICE_CHANGE,
            "price_changes": [
                {
                    **_PRICE_CHANGE["price_changes"][0],
                    "publisher_epoch": _EPOCH,
                    "level_mutation_seq": 5,
                }
            ],
        }
    )

    assert isinstance(change, MarketPriceChangeEvent)
    assert change.payload.price_changes[0].sequence == OrderBookSequence(epoch=_EPOCH, value=5)


def test_book_sequence_is_none_when_the_epoch_is_empty() -> None:
    book = parse_market_event({**_BOOK, "publisher_epoch": "", "level_mutation_seq": "0"})

    assert isinstance(book, MarketBookEvent)
    assert book.payload.sequence is None


def _at(value: int, epoch: str = "epoch-1") -> OrderBookSequence:
    return OrderBookSequence(epoch=epoch, value=value)


@pytest.mark.parametrize(
    ("current", "update", "expected"),
    [
        (_at(5), _at(6), OrderBookUpdateAction.APPLY),
        (_at(5), _at(5), OrderBookUpdateAction.IGNORE),
        (_at(5), _at(3), OrderBookUpdateAction.IGNORE),
        (_at(5), _at(7), OrderBookUpdateAction.RESYNC),
        (_at(5), _at(6, "epoch-2"), OrderBookUpdateAction.RESYNC),
        (None, _at(9), OrderBookUpdateAction.APPLY),
        (_at(5), None, OrderBookUpdateAction.APPLY),
    ],
    ids=("next", "same", "older", "skipped", "new-epoch", "unknown-book", "unsequenced"),
)
def test_check_order_book_update(
    current: OrderBookSequence | None,
    update: OrderBookSequence | None,
    expected: OrderBookUpdateAction,
) -> None:
    assert check_order_book_update(current, update) is expected


def test_check_order_book_update_keeps_resyncing_until_the_next_snapshot() -> None:
    position = _at(5)

    assert check_order_book_update(position, _at(7)) is OrderBookUpdateAction.RESYNC
    assert check_order_book_update(position, _at(8)) is OrderBookUpdateAction.RESYNC
    assert check_order_book_update(_at(10), _at(11)) is OrderBookUpdateAction.APPLY


def test_last_trade_price_event_parses() -> None:
    event = parse_market_event(_LAST_TRADE)
    assert isinstance(event, MarketLastTradePriceEvent)
    assert event.payload.token_id == "token-a"
    assert event.payload.transaction_hash == "0xhash"


def test_tick_size_change_event_parses() -> None:
    event = parse_market_event(_TICK)
    assert isinstance(event, MarketTickSizeChangeEvent)
    assert event.payload.token_id == "token-a"


def test_best_bid_ask_event_parses() -> None:
    event = parse_market_event(_BBA)
    assert isinstance(event, MarketBestBidAskEvent)
    assert event.payload.token_id == "token-a"
    assert event.payload.spread is not None


def test_new_market_event_parses_with_assets_ids_aliased() -> None:
    event = parse_market_event(_NEW_MARKET)
    assert isinstance(event, NewMarketEvent)
    assert event.payload.market == "0xmarket"
    assert event.payload.condition_id == "0x" + "11" * 32
    assert event.payload.token_ids == ("token-a", "token-b")
    assert event.payload.active is True


def test_market_resolved_event_parses_winning_asset_id_alias() -> None:
    event = parse_market_event(_RESOLVED)
    assert isinstance(event, MarketResolvedEvent)
    assert event.payload.winning_token_id == "token-a"
    assert event.payload.token_ids == ("token-a", "token-b")


def test_discriminator_rejects_unknown_event_type() -> None:
    with pytest.raises(ValidationError):
        parse_market_event({"event_type": "unknown_event", "market": "x"})


def test_missing_required_field_raises() -> None:
    payload = dict(_BOOK)
    del payload["asset_id"]
    with pytest.raises(ValidationError):
        parse_market_event(payload)


def test_order_side_normalized_to_uppercase() -> None:
    payload = dict(_LAST_TRADE) | {"side": "sell"}
    event = parse_market_event(payload)
    assert isinstance(event, MarketLastTradePriceEvent)
    assert event.payload.side == "SELL"


def test_order_side_normalized_in_nested_price_change() -> None:
    payload: dict[str, Any] = {
        **_PRICE_CHANGE,
        "price_changes": [
            {
                "asset_id": "token-a",
                "price": "0.5",
                "size": "10",
                "side": "buy",
            }
        ],
    }
    event = parse_market_event(payload)
    assert isinstance(event, MarketPriceChangeEvent)
    assert event.payload.price_changes[0].side == "BUY"


def test_timestamp_parsed_to_utc_datetime() -> None:
    from datetime import UTC, datetime

    event = parse_market_event(_BOOK)
    assert isinstance(event, MarketBookEvent)
    assert event.payload.timestamp == datetime.fromtimestamp(1710000000, tz=UTC)
    assert event.payload.timestamp is not None
    assert event.payload.timestamp.tzinfo is UTC


def test_empty_string_timestamp_normalized_to_none() -> None:
    payload = dict(_BOOK) | {"timestamp": ""}
    event = parse_market_event(payload)
    assert isinstance(event, MarketBookEvent)
    assert event.payload.timestamp is None


def test_invalid_timestamp_raises_validation_error() -> None:
    payload = dict(_BOOK) | {"timestamp": "not-a-number"}
    with pytest.raises(ValidationError):
        parse_market_event(payload)


@pytest.mark.parametrize(
    "bad_value",
    [
        "-1710000000000",  # negative
        "+1710000000000",  # signed
        " 1710000000000",  # leading whitespace
        "1710000000000 ",  # trailing whitespace
        "1.7e12",  # scientific
        "1710000000000.0",  # decimal
        "0x123",  # hex
    ],
)
def test_loose_numeric_strings_rejected_as_epoch_ms(bad_value: str) -> None:
    payload = dict(_BOOK) | {"timestamp": bad_value}
    with pytest.raises(ValidationError):
        parse_market_event(payload)


def test_new_market_game_start_time_parsed_to_datetime() -> None:
    from datetime import UTC, datetime

    payload = dict(_NEW_MARKET) | {"game_start_time": "1710000000000"}
    event = parse_market_event(payload)
    assert isinstance(event, NewMarketEvent)
    assert event.payload.game_start_time == datetime.fromtimestamp(1710000000, tz=UTC)


@pytest.mark.parametrize("game_start_time", ["0", "1", "1710000000", "99999999999"])
def test_new_market_numeric_game_start_time_preserves_millisecond_units(
    game_start_time: str,
) -> None:
    from datetime import UTC, datetime

    event = parse_market_event(dict(_NEW_MARKET) | {"game_start_time": game_start_time})
    assert isinstance(event, NewMarketEvent)
    assert event.payload.game_start_time == datetime.fromtimestamp(
        int(game_start_time) / 1000, tz=UTC
    )


@pytest.mark.parametrize("game_start_time", ["9" * 1000, 10**1000], ids=["string", "integer"])
def test_new_market_out_of_range_game_start_time_is_validation_error(
    game_start_time: object,
) -> None:
    with pytest.raises(ValidationError):
        parse_market_event(dict(_NEW_MARKET) | {"game_start_time": game_start_time})


@pytest.mark.parametrize(
    "game_start_time",
    [
        "2026-10-17 23:30:00+00",  # as sent on the stream
        "2026-10-17 23:30:00+00:00",
        "2026-10-17T23:30:00Z",
        "2026-10-17T23:30:00+00:00",
        "2026-10-17 23:30:00",  # naive is read as UTC
    ],
)
def test_new_market_game_start_time_accepts_datetime_strings(game_start_time: str) -> None:
    from datetime import UTC, datetime

    payload = dict(_NEW_MARKET) | {"game_start_time": game_start_time}
    event = parse_market_event(payload)
    assert isinstance(event, NewMarketEvent)
    assert event.payload.game_start_time == datetime(2026, 10, 17, 23, 30, tzinfo=UTC)


def test_new_market_game_start_time_keeps_explicit_offset() -> None:
    from datetime import UTC, datetime, timedelta, timezone

    payload = dict(_NEW_MARKET) | {"game_start_time": "2026-10-17 23:30:00.123456-05"}
    event = parse_market_event(payload)
    assert isinstance(event, NewMarketEvent)
    expected = datetime(2026, 10, 17, 23, 30, 0, 123456, tzinfo=timezone(timedelta(hours=-5)))
    start = event.payload.game_start_time
    assert start == expected
    assert start is not None
    assert start.astimezone(UTC) == datetime(2026, 10, 18, 4, 30, 0, 123456, tzinfo=UTC)


def test_new_market_empty_game_start_time_normalized_to_none() -> None:
    payload = dict(_NEW_MARKET) | {"game_start_time": ""}
    event = parse_market_event(payload)
    assert isinstance(event, NewMarketEvent)
    assert event.payload.game_start_time is None


def test_new_market_timestamp_still_rejects_datetime_strings() -> None:
    payload = dict(_NEW_MARKET) | {"timestamp": "2026-10-17 23:30:00+00"}
    with pytest.raises(ValidationError):
        parse_market_event(payload)


def test_last_trade_empty_string_fee_rate_bps_parsed_as_none() -> None:
    payload = dict(_LAST_TRADE) | {"fee_rate_bps": ""}
    event = parse_market_event(payload)
    assert isinstance(event, MarketLastTradePriceEvent)
    assert event.payload.fee_rate_bps is None


def test_price_change_empty_string_best_bid_ask_parsed_as_none() -> None:
    # The wire sends "" for best_bid/best_ask when they are absent.
    price_change = dict(_PRICE_CHANGE["price_changes"][0]) | {"best_bid": "", "best_ask": ""}
    payload = dict(_PRICE_CHANGE) | {"price_changes": [price_change]}
    event = parse_market_event(payload)
    assert isinstance(event, MarketPriceChangeEvent)
    assert event.payload.price_changes[0].best_bid is None
    assert event.payload.price_changes[0].best_ask is None


def test_best_bid_ask_empty_strings_parsed_as_none() -> None:
    payload = dict(_BBA) | {"best_bid": "", "best_ask": "", "spread": ""}
    event = parse_market_event(payload)
    assert isinstance(event, MarketBestBidAskEvent)
    assert event.payload.best_bid is None
    assert event.payload.best_ask is None
    assert event.payload.spread is None


def test_empty_string_required_decimal_rejected() -> None:
    # "" only means absent for optional decimals; required ones stay strict.
    payload = dict(_LAST_TRADE) | {"price": ""}
    with pytest.raises(ValidationError):
        parse_market_event(payload)


def test_market_payload_annotations_expose_canonical_types() -> None:
    price_change_hints = get_type_hints(PriceChange, include_extras=True)
    assert price_change_hints["price"] is Decimal
    assert price_change_hints["best_bid"] == (Decimal | None)
    assert price_change_hints["side"] == Literal["BUY", "SELL"]

    book_hints = get_type_hints(MarketBookPayload, include_extras=True)
    assert book_hints["timestamp"] == (datetime | None)
    assert book_hints["tick_size"] == (Decimal | None)


def test_market_payload_constructor_signatures_expose_canonical_types() -> None:
    price_change_parameters = inspect.signature(PriceChange).parameters
    assert price_change_parameters["price"].annotation is Decimal
    assert price_change_parameters["best_bid"].annotation == (Decimal | None)
    assert price_change_parameters["side"].annotation == Literal["BUY", "SELL"]

    last_trade_parameters = inspect.signature(MarketLastTradePricePayload).parameters
    assert last_trade_parameters["timestamp"].annotation == (datetime | None)
    assert last_trade_parameters["fee_rate_bps"].annotation == (Decimal | None)


def test_market_event_keeps_discriminated_union_metadata() -> None:
    assert get_origin(MarketEvent) is Annotated
    event_union, metadata = get_args(MarketEvent)
    assert get_args(event_union) == (
        MarketBookEvent,
        MarketPriceChangeEvent,
        MarketLastTradePriceEvent,
        MarketTickSizeChangeEvent,
        MarketBestBidAskEvent,
        NewMarketEvent,
        MarketResolvedEvent,
    )
    assert metadata.discriminator == "type"


def test_optional_market_decimal_annotations_are_consistent() -> None:
    hints = get_type_hints(MarketBestBidAskPayload, include_extras=True)
    assert hints["best_bid"] == (Decimal | None)
    assert hints["best_ask"] == (Decimal | None)
    assert hints["spread"] == (Decimal | None)

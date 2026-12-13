import inspect
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, get_args, get_origin, get_type_hints

import pytest
from pydantic import ValidationError

from polymarket.models.clob.account import TradeStatus
from polymarket.models.clob.user_events import (
    UserAutoRedeemEvent,
    UserComboAutoRedeemEvent,
    UserEvent,
    UserOrderEvent,
    UserOrderPayload,
    UserTradeEvent,
    UserTradeMakerOrder,
    UserTradePayload,
    parse_user_event,
    parse_user_events,
)
from polymarket.models.types import OrderSide
from polymarket.streams import KnownUserOrderStatus, UserOrderStatus

_ORDER_PLACEMENT: dict[str, Any] = {
    "event_type": "order",
    "id": "ord-1",
    "owner": "0xowner",
    "market": "0xMARKET",
    "asset_id": "token-1",
    "side": "buy",
    "original_size": "100.0",
    "size_matched": "0.0",
    "price": "0.50",
    "type": "PLACEMENT",
    "timestamp": "1710000000000",
    "created_at": 1710000000,
    "expiration": 1730000000,
    "status": "LIVE",
    "order_type": "GTC",
    "maker_address": "0xmaker",
    "order_owner": "0xorderowner",
    "associate_trades": ["trade-1", "trade-2"],
}

_TRADE: dict[str, Any] = {
    "event_type": "trade",
    "type": "TRADE",
    "id": "trd-1",
    "taker_order_id": "ord-9",
    "market": "0xMARKET",
    "asset_id": "token-1",
    "side": "SELL",
    "size": "10.0",
    "price": "0.51",
    "status": "MATCHED",
    "owner": "0xowner",
    "timestamp": "1710000000000",
    "fee_rate_bps": "25",
    "match_time": 1710000000,
    "trader_side": "taker",
    "maker_orders": [
        {
            "order_id": "ord-X",
            "owner": "0xother",
            "matched_amount": "10",
            "price": "0.51",
            "asset_id": "token-1",
            "side": "BUY",
        }
    ],
}


def test_user_payload_annotations_expose_canonical_types() -> None:
    order_hints = get_type_hints(UserOrderPayload, include_extras=True)
    maker_hints = get_type_hints(UserTradeMakerOrder, include_extras=True)
    trade_hints = get_type_hints(UserTradePayload, include_extras=True)

    assert order_hints["side"] == OrderSide
    assert order_hints["original_size"] is Decimal
    assert order_hints["timestamp"] == (datetime | None)
    assert order_hints["expires_at"] == (datetime | None)
    assert order_hints["status"] == (UserOrderStatus | None)
    assert maker_hints["fee_rate_bps"] == (Decimal | None)
    assert trade_hints["status"] == TradeStatus
    assert trade_hints["trader_side"] == (Literal["TAKER", "MAKER"] | None)


def test_user_payload_signature_exposes_canonical_types() -> None:
    parameters = inspect.signature(UserTradePayload).parameters

    assert parameters["side"].annotation == OrderSide
    assert parameters["size"].annotation is Decimal
    assert parameters["status"].annotation == TradeStatus
    assert parameters["timestamp"].annotation == (datetime | None)
    assert parameters["fee_rate_bps"].annotation == (Decimal | None)
    assert parameters["trader_side"].annotation == (Literal["TAKER", "MAKER"] | None)


def test_user_event_keeps_discriminated_union_metadata() -> None:
    union, metadata = get_args(UserEvent)

    assert get_origin(UserEvent) is Annotated
    assert union == (
        UserOrderEvent | UserTradeEvent | UserAutoRedeemEvent | UserComboAutoRedeemEvent
    )
    assert metadata.discriminator == "type"


def test_order_placement_parses_with_normalized_envelope() -> None:
    event = parse_user_event(_ORDER_PLACEMENT)
    assert isinstance(event, UserOrderEvent)
    assert event.topic == "user"
    assert event.type == "order"
    assert event.payload.id == "ord-1"
    assert event.payload.order_event_type == "PLACEMENT"
    assert event.payload.token_id == "token-1"
    assert event.payload.side == "BUY"
    assert event.payload.original_size == 100  # noqa: PLR2004
    assert event.payload.status is KnownUserOrderStatus.LIVE
    assert event.payload.order_type == "GTC"
    assert event.payload.associate_trades == ("trade-1", "trade-2")


@pytest.mark.parametrize(
    "status",
    [
        "CANCELED",
        "INVALID",
        "CANCELED_MARKET_RESOLVED",
        "CANCELED_MARKET_NOT_READY",
        "CANCELED_NOT_ENOUGH_BALANCE",
        "CANCELED_MARKET_NOT_FOUND",
        "CANCELED_EXPIRED_ORDER",
        "CANCELED_ORDER_TIMED_OUT",
        "CANCELED_order couldn't be fully filled. FOK orders are fully filled or killed.",
    ],
)
def test_order_cancellation_statuses_parse(status: str) -> None:
    event = parse_user_event({**_ORDER_PLACEMENT, "type": "CANCELLATION", "status": status})
    assert isinstance(event, UserOrderEvent)
    assert event.payload.status == status


def test_parse_user_events_keeps_invalid_cancellation() -> None:
    events, dropped = parse_user_events(
        [{**_ORDER_PLACEMENT, "type": "CANCELLATION", "status": "INVALID"}]
    )
    assert dropped == 0
    assert len(events) == 1
    assert isinstance(events[0], UserOrderEvent)
    assert events[0].payload.status is KnownUserOrderStatus.INVALID


def test_parse_user_events_preserves_future_order_status() -> None:
    events, dropped = parse_user_events([{**_ORDER_PLACEMENT, "status": "FUTURE_STATUS"}])
    assert dropped == 0
    assert len(events) == 1
    assert isinstance(events[0], UserOrderEvent)
    assert events[0].payload.status == "FUTURE_STATUS"


def test_order_side_normalized_to_upper() -> None:
    event = parse_user_event({**_ORDER_PLACEMENT, "side": "sell"})
    assert isinstance(event, UserOrderEvent)
    assert event.payload.side == "SELL"


def test_order_timestamp_accepts_epoch_seconds() -> None:
    from datetime import UTC, datetime

    event = parse_user_event({**_ORDER_PLACEMENT, "timestamp": "1672290701"})
    assert isinstance(event, UserOrderEvent)
    assert event.payload.timestamp == datetime.fromtimestamp(1672290701, tz=UTC)


def test_order_timestamp_accepts_epoch_milliseconds() -> None:
    from datetime import UTC, datetime

    event = parse_user_event({**_ORDER_PLACEMENT, "timestamp": "1710000000000"})
    assert isinstance(event, UserOrderEvent)
    assert event.payload.timestamp == datetime.fromtimestamp(1710000000.0, tz=UTC)


def test_order_seconds_fields_parsed_from_wire() -> None:
    from datetime import UTC, datetime

    event = parse_user_event(
        {**_ORDER_PLACEMENT, "created_at": "1710000000", "expiration": "1730000000"}
    )
    assert isinstance(event, UserOrderEvent)
    assert event.payload.created_at == datetime.fromtimestamp(1710000000, tz=UTC)
    assert event.payload.expires_at == datetime.fromtimestamp(1730000000, tz=UTC)


def test_order_expires_at_zero_becomes_none() -> None:
    event = parse_user_event({**_ORDER_PLACEMENT, "expiration": "0"})
    assert isinstance(event, UserOrderEvent)
    assert event.payload.expires_at is None


def test_trade_timestamp_accepts_epoch_seconds() -> None:
    from datetime import UTC, datetime

    event = parse_user_event({**_TRADE, "timestamp": "1672290701"})
    assert isinstance(event, UserTradeEvent)
    assert event.payload.timestamp == datetime.fromtimestamp(1672290701, tz=UTC)


def test_trade_timestamp_accepts_epoch_milliseconds() -> None:
    from datetime import UTC, datetime

    event = parse_user_event({**_TRADE, "timestamp": "1710000000000"})
    assert isinstance(event, UserTradeEvent)
    assert event.payload.timestamp == datetime.fromtimestamp(1710000000.0, tz=UTC)


def test_trade_seconds_fields_parsed_from_wire() -> None:
    from datetime import UTC, datetime

    event = parse_user_event({**_TRADE, "match_time": "1710000000", "last_update": "1710000050"})
    assert isinstance(event, UserTradeEvent)
    assert event.payload.matched_at == datetime.fromtimestamp(1710000000, tz=UTC)
    assert event.payload.updated_at == datetime.fromtimestamp(1710000050, tz=UTC)


@pytest.mark.parametrize("status", ["MATCHED", "CONFIRMED"])
def test_trade_prefers_match_time_micro_for_matched_at(status: str) -> None:
    from datetime import UTC, datetime

    event = parse_user_event(
        {
            **_TRADE,
            "status": status,
            "match_time": "1710000000",
            "last_update": "1710000050",
            "match_time_micro": "1710000000123456",
        }
    )
    assert isinstance(event, UserTradeEvent)
    assert event.payload.status == status
    assert event.payload.matched_at == datetime(2024, 3, 9, 16, 0, 0, 123456, tzinfo=UTC)
    assert event.payload.updated_at == datetime.fromtimestamp(1710000050, tz=UTC)


def test_trade_matched_at_accepts_matchtime_alias() -> None:
    from datetime import UTC, datetime

    wire = {k: v for k, v in _TRADE.items() if k != "match_time"}
    wire["matchtime"] = "1710000000"
    event = parse_user_event(wire)
    assert isinstance(event, UserTradeEvent)
    assert event.payload.matched_at == datetime.fromtimestamp(1710000000, tz=UTC)


def test_trade_matched_at_prefers_match_time_when_both_aliases_present() -> None:
    from datetime import UTC, datetime

    event = parse_user_event({**_TRADE, "match_time": "1710000000", "matchtime": "9999999999"})
    assert isinstance(event, UserTradeEvent)
    assert event.payload.matched_at == datetime.fromtimestamp(1710000000, tz=UTC)


def test_trade_parses_with_maker_orders() -> None:
    event = parse_user_event(_TRADE)
    assert isinstance(event, UserTradeEvent)
    assert event.type == "trade"
    assert event.payload.status == "MATCHED"
    assert event.payload.trader_side == "TAKER"
    assert event.payload.maker_orders is not None
    assert len(event.payload.maker_orders) == 1
    assert event.payload.maker_orders[0].order_id == "ord-X"
    assert event.payload.maker_orders[0].token_id == "token-1"
    assert event.payload.maker_orders[0].side == "BUY"


def test_trade_status_long_form_normalized_to_short() -> None:
    event = parse_user_event({**_TRADE, "status": "TRADE_STATUS_CONFIRMED"})
    assert isinstance(event, UserTradeEvent)
    assert event.payload.status == "CONFIRMED"


def test_trade_status_short_form_passes_through() -> None:
    event = parse_user_event({**_TRADE, "status": "MINED"})
    assert isinstance(event, UserTradeEvent)
    assert event.payload.status == "MINED"


def test_unknown_event_type_raises() -> None:
    with pytest.raises(ValidationError):
        parse_user_event({**_ORDER_PLACEMENT, "event_type": "made_up"})


def test_missing_event_type_raises() -> None:
    payload = {k: v for k, v in _ORDER_PLACEMENT.items() if k != "event_type"}
    with pytest.raises(ValueError, match="missing event_type"):
        parse_user_event(payload)


def test_missing_required_field_raises() -> None:
    payload = {k: v for k, v in _ORDER_PLACEMENT.items() if k != "id"}
    with pytest.raises(ValidationError):
        parse_user_event(payload)


def test_pre_enveloped_input_passes_through() -> None:
    pre_enveloped = {
        "topic": "user",
        "type": "order",
        "payload": {k: v for k, v in _ORDER_PLACEMENT.items() if k != "event_type"},
    }
    event = parse_user_event(pre_enveloped)
    assert isinstance(event, UserOrderEvent)
    assert event.payload.id == "ord-1"


def test_parse_user_events_batches_arrays() -> None:
    events, dropped = parse_user_events([_ORDER_PLACEMENT, _TRADE])
    assert dropped == 0
    assert len(events) == 2
    assert isinstance(events[0], UserOrderEvent)
    assert isinstance(events[1], UserTradeEvent)


def test_parse_user_events_drops_malformed() -> None:
    events, dropped = parse_user_events([_ORDER_PLACEMENT, {"bogus": True}, _TRADE])
    assert dropped == 1
    assert len(events) == 2


def test_trade_empty_string_fee_rate_bps_parsed_as_none() -> None:
    # The user channel sends "" when a trade carries no fee.
    event = parse_user_event({**_TRADE, "fee_rate_bps": ""})
    assert isinstance(event, UserTradeEvent)
    assert event.payload.fee_rate_bps is None


def test_trade_maker_order_empty_string_fee_rate_bps_parsed_as_none() -> None:
    maker_order = {**_TRADE["maker_orders"][0], "fee_rate_bps": ""}
    event = parse_user_event({**_TRADE, "maker_orders": [maker_order]})
    assert isinstance(event, UserTradeEvent)
    assert event.payload.maker_orders is not None
    assert event.payload.maker_orders[0].fee_rate_bps is None


def test_trade_fee_rate_bps_still_parsed_when_present() -> None:
    from decimal import Decimal

    event = parse_user_event(_TRADE)
    assert isinstance(event, UserTradeEvent)
    assert event.payload.fee_rate_bps == Decimal("25")


def test_trade_empty_string_required_decimal_rejected() -> None:
    # "" only means absent for optional decimals; required ones stay strict.
    with pytest.raises(ValidationError):
        parse_user_event({**_TRADE, "price": ""})


def test_redemptions_normalize_with_valid_neighbors() -> None:
    condition = "0x" + "ab" * 32
    combo = "0x03" + "cd" * 30
    redemption = {
        "event_type": "auto_redeem",
        "owner": "test-owner",
        "proxy_wallet": "0x" + "12" * 20,
        "txn_hash": "0x" + "34" * 32,
        "condition_id": condition,
        "amount": "1.25",
        "question": "",
        "image": "",
        "slug": "",
        "neg_risk": False,
        "timestamp": "1700000000000",
        "position_id": "",
        "outcome_index": 0,
        "legs": 0,
    }
    events, dropped = parse_user_events(
        [
            _ORDER_PLACEMENT,
            redemption,
            {"event_type": "future_event"},
            {
                **redemption,
                "event_type": "combo_auto_redeem",
                "condition_id": combo + "01",
                "position_id": "123",
                "outcome_index": 1,
                "legs": 2,
            },
            {**redemption, "amount": "invalid"},
            _TRADE,
        ]
    )
    assert dropped == 2
    assert [event.type for event in events] == [
        "order",
        "auto_redeem",
        "combo_auto_redeem",
        "trade",
    ]
    ordinary, combination = events[1:3]
    assert isinstance(ordinary, UserAutoRedeemEvent)
    assert isinstance(combination, UserComboAutoRedeemEvent)
    assert ordinary.payload.amount == Decimal("1.25")
    assert ordinary.payload.wallet == redemption["proxy_wallet"]
    assert ordinary.payload.transaction_hash == redemption["txn_hash"]
    assert ordinary.payload.timestamp.isoformat() == "2023-11-14T22:13:20+00:00"
    assert ordinary.payload.question is None
    assert ordinary.payload.image is None
    assert ordinary.payload.slug is None
    assert combination.payload.condition_id == combo
    assert combination.payload.slug is None
    assert combination.payload.position_id == "123"
    assert combination.payload.outcome_index == 1 and combination.payload.legs == 2

"""Perps realtime event parsing tests."""

import inspect
from collections import UserDict
from datetime import UTC, datetime
from decimal import Decimal
from typing import get_args, get_type_hints

import pytest
from pydantic import ValidationError
from pydantic.fields import FieldInfo

from polymarket.models.perps import PerpsPositionDeleveragedNotification
from polymarket.models.perps.events import (
    PerpsMarketEvent,
    PerpsNotificationEvent,
    PerpsResyncEvent,
    PerpsSessionEvent,
    PerpsTradeEvent,
    _SessionUpdateEvent,  # pyright: ignore[reportPrivateUsage]
)
from polymarket.models.perps.notifications import (
    PerpsCrossLiquidationWarningNotification,
    PerpsIsolatedLiquidationWarningNotification,
    PerpsLiquidationWarningNotification,
    PerpsNotification,
    PerpsNotificationEntry,
    PerpsPositionChangeNotification,
    PerpsPositionClosedNotification,
    PerpsPositionLiquidatedNotification,
)
from polymarket.models.perps.orders import PerpsOrder


def test_order_model_normalizes_reduce_only_response_field() -> None:
    order = PerpsOrder.parse_response(
        {
            "order_id": 5,
            "instrument_id": 1,
            "buy": True,
            "price": "0.5",
            "quantity": "10",
            "tif": "gtc",
            "post_only": False,
            "ro": True,
            "status": "open",
            "resting_quantity": "10",
            "filled_quantity": "0",
            "created_timestamp": 1751500000000,
            "updated_timestamp": 1751500000001,
        }
    )

    assert order.reduce_only is True


def _notification_frame(notification: dict[str, object]) -> dict[str, object]:
    return {
        "ch": "notifications",
        "ts": 1751500000000,
        "ets": 1751499999000,
        "sq": 42,
        "data": notification,
    }


def _position_change_notification(**overrides: object) -> dict[str, object]:
    notification: dict[str, object] = {
        "id": "5f4a3c2b-1d0e-49f8-a7b6-c5d4e3f2a1b0",
        "type": "position_increased",
        "instrument_id": 3,
        "side": "short",
        "size": "1.5",
        "avg_price": "99.5",
        "leverage": 4,
    }
    notification.update(overrides)
    return notification


def test_session_notification_event_parses_position_change() -> None:
    event = parse_notification(
        _notification_frame(_position_change_notification(order_type="stop_loss"))
    )
    assert isinstance(event, PerpsNotificationEvent)
    assert event.sequence == 42
    assert isinstance(event.payload, PerpsPositionChangeNotification)
    assert event.payload.type == "position_increased"
    assert event.payload.size == Decimal("1.5")
    assert event.payload.order_type == "stop_loss"


def test_session_notification_event_parses_position_closed_without_order_type() -> None:
    event = parse_notification(
        _notification_frame(
            {
                "id": "5f4a3c2b-1d0e-49f8-a7b6-c5d4e3f2a1b0",
                "type": "position_closed",
                "instrument_id": 3,
                "side": "long",
                "size": "1.5",
                "avg_price": "99.5",
                "pnl": "-0.25",
            }
        )
    )
    assert isinstance(event, PerpsNotificationEvent)
    assert isinstance(event.payload, PerpsPositionClosedNotification)
    assert event.payload.pnl == Decimal("-0.25")
    assert event.payload.order_type is None


def test_session_notification_event_parses_liquidation_warning_variants() -> None:
    isolated = parse_notification(
        _notification_frame(
            {
                "id": "5f4a3c2b-1d0e-49f8-a7b6-c5d4e3f2a1b0",
                "type": "liquidation_warning",
                "margin_type": "isolated",
                "instrument_id": 3,
                "mark_price": "100",
                "liq_price": "95",
            }
        )
    )
    assert isinstance(isolated, PerpsNotificationEvent)
    assert isinstance(isolated.payload, PerpsIsolatedLiquidationWarningNotification)
    assert isolated.payload.liquidation_price == Decimal("95")

    cross = parse_notification(
        _notification_frame(
            {
                "id": "5f4a3c2b-1d0e-49f8-a7b6-c5d4e3f2a1b0",
                "type": "liquidation_warning",
                "margin_type": "cross",
                "instrument_id": None,
                "mark_price": "100",
                "affected_instruments": [3, 5],
            }
        )
    )
    assert isinstance(cross, PerpsNotificationEvent)
    assert isinstance(cross.payload, PerpsCrossLiquidationWarningNotification)
    assert cross.payload.affected_instruments == (3, 5)


def test_session_notification_event_parses_position_liquidated_with_null_pnl() -> None:
    event = parse_notification(
        _notification_frame(
            {
                "id": "5f4a3c2b-1d0e-49f8-a7b6-c5d4e3f2a1b0",
                "type": "position_liquidated",
                "instrument_id": 3,
                "side": "long",
                "size_closed": "1.5",
                "pnl": None,
                "margin_type": "cross",
                "via_backstop": True,
            }
        )
    )
    assert isinstance(event, PerpsNotificationEvent)
    assert isinstance(event.payload, PerpsPositionLiquidatedNotification)
    assert event.payload.pnl is None
    assert event.payload.via_backstop is True


def test_session_notification_with_unknown_type_fails_validation() -> None:
    with pytest.raises(ValidationError):
        parse_notification(
            _notification_frame(
                {"id": "5f4a3c2b-1d0e-49f8-a7b6-c5d4e3f2a1b0", "type": "new_notification_kind"}
            )
        )


@pytest.mark.parametrize("margin_type", ["cross", "isolated"])
def test_session_notification_parses_adl_with_exact_decimals(margin_type: str) -> None:
    event = parse_notification(
        _notification_frame(
            {
                "id": "5f4a3c2b-1d0e-49f8-a7b6-c5d4e3f2a1b0",
                "type": "position_deleveraged",
                "instrument_id": 3,
                "side": "short",
                "size_closed": "0.01234567890123456789",
                "price": "52000.125",
                "pnl": "130.125",
                "margin_type": margin_type,
            }
        )
    )
    assert isinstance(event, PerpsNotificationEvent)
    assert event.payload.type == "position_deleveraged"
    assert event.payload.instrument_id == 3
    assert event.payload.size_closed == Decimal("0.01234567890123456789")
    assert event.payload.price == Decimal("52000.125")
    assert event.payload.pnl == Decimal("130.125")
    assert event.payload.margin_type == margin_type
    assert event.timestamp == datetime.fromtimestamp(1751500000, tz=UTC)
    assert event.sequence == 42


@pytest.mark.parametrize("field", ["instrument_id", "price", "pnl"])
def test_adl_history_requires_concrete_instrument_and_settlement_values(field: str) -> None:
    notification: dict[str, object] = {
        "id": "6ab1e47f-9b8c-5eaf-8f9b-7c8d9e0f1a2b",
        "type": "position_deleveraged",
        "instrument_id": 1,
        "side": "short",
        "size_closed": "0.01",
        "price": "52000",
        "pnl": "130",
        "margin_type": "cross",
    }
    notification[field] = None
    with pytest.raises(ValidationError):
        PerpsNotificationEntry.model_validate({"notification": notification, "ts": 1751500000000})


@pytest.mark.parametrize("value", [True, [], object()])
def test_notification_decimal_fields_keep_exact_perps_validation(value: object) -> None:
    with pytest.raises(ValidationError, match="expected decimal-ish value"):
        parse_notification(_notification_frame(_position_change_notification(size=value)))


def test_notification_decimal_fields_accept_numbers_via_exact_string_conversion() -> None:
    event = parse_notification(
        _notification_frame(_position_change_notification(size=2, avg_price=99.25))
    )
    assert isinstance(event, PerpsNotificationEvent)
    assert isinstance(event.payload, PerpsPositionChangeNotification)
    assert event.payload.size == Decimal("2")
    assert event.payload.avg_price == Decimal("99.25")


@pytest.mark.parametrize("timestamp", [None, True, 1751500000000.0, "1751500000000"])
def test_required_event_timestamp_keeps_exact_epoch_ms_validation(timestamp: object) -> None:
    frame = _notification_frame(_position_change_notification())
    frame["ts"] = timestamp
    with pytest.raises(ValidationError):
        parse_notification(frame)


def test_required_event_timestamp_rejects_invalid_value_in_generic_mapping() -> None:
    with pytest.raises(ValidationError):
        PerpsNotificationEvent.model_validate(
            UserDict(
                {
                    "type": "notification",
                    "channel": "notifications",
                    "timestamp": "1751500000000",
                    "sequence": 42,
                    "payload": _position_change_notification(),
                }
            )
        )


def test_resync_optional_timestamp_preserves_missing_none_and_epoch_ms_semantics() -> None:
    missing = PerpsResyncEvent.model_validate({"reason": "reconnect"})
    explicit_none = PerpsResyncEvent.model_validate({"reason": "reconnect", "timestamp": None})
    epoch = PerpsResyncEvent.model_validate({"reason": "sequence_gap", "timestamp": 1751500000000})

    assert missing.timestamp is None
    assert explicit_none.timestamp is None
    assert epoch.timestamp == datetime.fromtimestamp(1751500000, tz=UTC)


@pytest.mark.parametrize("timestamp", [True, 1751500000000.0, "1751500000000"])
def test_resync_optional_timestamp_rejects_non_epoch_ms_values(timestamp: object) -> None:
    with pytest.raises(ValidationError):
        PerpsResyncEvent.model_validate({"reason": "reconnect", "timestamp": timestamp})


def test_resync_timestamp_rejects_invalid_value_in_generic_mapping() -> None:
    with pytest.raises(ValidationError):
        PerpsResyncEvent.model_validate(
            UserDict({"reason": "reconnect", "timestamp": "1751500000000"})
        )


def test_notification_entry_timestamp_aliases_keep_optional_read_semantics() -> None:
    entry = PerpsNotificationEntry.model_validate(
        {
            "notification": _position_change_notification(),
            "read_at": None,
            "ts": 1751500000000,
        }
    )
    named = PerpsNotificationEntry.model_validate(
        {
            "notification": _position_change_notification(),
            "timestamp": 1751500000000,
        }
    )

    assert entry.read_at is None
    assert entry.timestamp == datetime.fromtimestamp(1751500000, tz=UTC)
    assert named.timestamp == entry.timestamp


@pytest.mark.parametrize("field", ["read_at", "ts"])
def test_notification_entry_timestamp_aliases_reject_bool(field: str) -> None:
    data: dict[str, object] = {
        "notification": _position_change_notification(),
        "ts": 1751500000000,
    }
    data[field] = True
    with pytest.raises(ValidationError):
        PerpsNotificationEntry.model_validate(data)


def test_notification_entry_rejects_invalid_timestamp_in_generic_mapping() -> None:
    with pytest.raises(ValidationError):
        PerpsNotificationEntry.model_validate(
            UserDict(
                {
                    "notification": _position_change_notification(),
                    "ts": "1751500000000",
                }
            )
        )


def test_perps_notification_and_event_annotations_expose_canonical_types() -> None:
    position_hints = get_type_hints(PerpsPositionChangeNotification, include_extras=True)
    liquidated_hints = get_type_hints(PerpsPositionLiquidatedNotification, include_extras=True)
    entry_hints = get_type_hints(PerpsNotificationEntry, include_extras=True)
    trade_hints = get_type_hints(PerpsTradeEvent, include_extras=True)
    resync_hints = get_type_hints(PerpsResyncEvent, include_extras=True)

    assert position_hints["size"] is Decimal
    assert position_hints["avg_price"] is Decimal
    assert liquidated_hints["pnl"] == Decimal | None
    deleveraged_hints = get_type_hints(PerpsPositionDeleveragedNotification, include_extras=True)
    assert deleveraged_hints["size_closed"] is Decimal
    assert deleveraged_hints["price"] is Decimal
    assert deleveraged_hints["pnl"] is Decimal
    assert entry_hints["read_at"] == datetime | None
    assert entry_hints["timestamp"] is datetime
    assert trade_hints["timestamp"] == (datetime | None)
    assert resync_hints["timestamp"] == datetime | None


def test_discriminated_union_metadata_survives_annotation_migration() -> None:
    aliases = (
        (PerpsLiquidationWarningNotification, "margin_type"),
        (PerpsNotification, "type"),
        (PerpsMarketEvent, "type"),
        (_SessionUpdateEvent, "type"),
    )
    for annotation, discriminator in aliases:
        metadata = get_args(annotation)[1:]
        assert any(
            isinstance(item, FieldInfo) and item.discriminator == discriminator for item in metadata
        )

    notification_hints = get_type_hints(PerpsNotificationEvent, include_extras=True)
    assert notification_hints["payload"] == PerpsNotification


def test_model_signatures_expose_canonical_types_and_timestamp_alias() -> None:
    notification_params = inspect.signature(PerpsPositionChangeNotification).parameters
    entry_params = inspect.signature(PerpsNotificationEntry).parameters
    trade_params = inspect.signature(PerpsTradeEvent).parameters
    resync_params = inspect.signature(PerpsResyncEvent).parameters

    assert notification_params["size"].annotation is Decimal
    assert notification_params["avg_price"].annotation is Decimal
    assert entry_params["read_at"].annotation == datetime | None
    assert entry_params["ts"].annotation is datetime
    assert "timestamp" not in entry_params
    assert trade_params["timestamp"].annotation == (datetime | None)
    assert resync_params["timestamp"].annotation == datetime | None


def test_notifications_resync_frame_parses_as_server_resync_event() -> None:
    event = parse_notification(
        {
            "ch": "notifications",
            "ts": 1751500000000,
            "ets": 1751499999000,
            "sq": 77,
            "type": "resync",
        }
    )
    assert isinstance(event, PerpsResyncEvent)
    assert event.reason == "server"
    assert event.channel == "notifications"
    assert event.sequence == 77
    assert event.timestamp is not None


def parse_notification(facts: dict[str, object]) -> PerpsSessionEvent:
    from polymarket._internal.streams.perps.account_events import account_events

    return next(account_events({"type": "notification", "facts": facts}))


@pytest.mark.parametrize("kind", ["candle", "tickers", "statistics"])
def test_public_state_and_native_precision(kind: str) -> None:
    from polymarket._internal.streams.perps.market_frames import InstrumentScale, parse_market_frame

    scale = InstrumentScale(instrument_id=7, price_decimals=3, quantity_decimals=2)
    common = {
        "type": kind,
        "schema": 0,
        "wal_identity": "1",
        "market": 7,
        "seq": str(2**64 - 1),
        "ts": 1751500000000,
        "ets": None,
        "sq": str(2**64 - 1),
    }
    if kind == "candle":
        data = {
            "interval": "5m",
            "status": "pending",
            "candles": [["1000000000", "12345", "12346", "12344", "12345", "2", str(2**90), False]],
        }
    elif kind == "tickers":
        data = {
            "ch": "tickers::7",
            "data": {
                "iid": 7,
                "idx": "1",
                "mark": "2",
                "last": None,
                "mid": None,
                "oi": "3",
                "fr": "0.1",
                "nxf": None,
            },
        }
    else:
        data = {
            "ch": "statistics::7",
            "data": {
                "iid": 7,
                "vol": "10",
                "open": "2",
                "klines": [[1751500000000, "1", "2", "1", "2", "10", str(2**90)]],
            },
        }
    event = parse_market_frame({**common, **data}, {7: scale})
    assert event and event.sequence == 2**64 - 1 and event.event_timestamp is None
    if event.type == "candle":
        bar = event.payload.candles[0]
        assert event.status == "pending" and not bar.closed and bar.close == Decimal("12.345")
        assert bar.trades == 2**90
    elif event.type == "ticker":
        assert event.payload.last_price is None and event.payload.next_funding is None
    elif event.type == "statistic":
        assert event.payload.klines[0].trades == 2**90

"""TWAP contract regressions: no network or live trading."""

from decimal import Decimal
from typing import Any

import pytest

from polymarket._internal.actions.perps.twaps import twap_arguments
from polymarket.errors import UserInputError
from polymarket.models.perps.twaps import PerpsTwap


def test_twap_signing_defaults_and_precision():
    args = twap_arguments(
        instrument_id=1, side="BUY", quantity=Decimal("1.000000000000000001"), duration_ms=300000
    )
    assert args == {
        "iid": 1,
        "buy": True,
        "qty": "1.000000000000000001",
        "dur": 300000,
        "rnd": False,
        "slip_bps": 0,
        "ro": False,
    }


@pytest.mark.parametrize(
    "options",
    [
        {"interval_ms": 31000},
        {"duration_ms": 299999},
        {"randomize": 1},
        {"slippage_bps": 10001},
        {"min_price": "1.000000000000000002", "max_price": "1.000000000000000001"},
        {"quantity": "0"},
    ],
)
def test_twap_rejects_invalid_complete_input(options: dict[str, Any]):
    args: dict[str, Any] = dict(instrument_id=1, side="BUY", quantity="1", duration_ms=300000)
    args.update(options)
    with pytest.raises(UserInputError):
        twap_arguments(**args)


def test_twap_response_types_and_aliases():
    run = PerpsTwap.parse_response(
        dict(
            twid=9007199254740991,
            iid=1,
            buy=True,
            qty="1.000000000000000001",
            fill="0.1",
            dur=300000,
            ivl=30000,
            rnd=False,
            slip_bps=0,
            min_px="0",
            max_px="0",
            ro=False,
            st="paused",
            slices=1,
            slice_count=10,
            sts=1767225600000,
            ets=1767225900000,
            cts=1767225600000,
        )
    )
    assert run.twap_id == 9007199254740991
    assert run.quantity == Decimal("1.000000000000000001")
    assert run.side == "BUY"
    assert run.started_at.year == 2026


def test_twap_full_options_and_decimal_normalization():
    args = twap_arguments(
        instrument_id=5,
        side="SELL",
        quantity="1e-8",
        duration_ms=3600000,
        interval_ms=60000,
        randomize=True,
        slippage_bps=10000,
        min_price="1.000000000000000001",
        max_price="1.000000000000000002",
        reduce_only=True,
        client_order_id="a" * 32,
    )
    assert args["qty"] == "0.00000001"


@pytest.mark.parametrize(
    "payload", [{"status": "ok", "twid": -1}, {"status": "ok", "twid": 2**64, "ts": 1767225600000}]
)
def test_twap_malformed_receipts_raise_sdk_error(payload: dict[str, Any]):
    from polymarket.errors import UnexpectedResponseError
    from polymarket.models.perps.twaps import PerpsTwapAccepted

    with pytest.raises(UnexpectedResponseError):
        PerpsTwapAccepted.parse_response(payload)

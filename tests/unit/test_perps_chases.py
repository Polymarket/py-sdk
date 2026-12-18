"""Chase input, compact signing and response boundaries."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from polymarket._internal.actions.perps.chases import chase_arguments
from polymarket.errors import UnexpectedResponseError, UserInputError
from polymarket.models.perps.chases import PerpsChase


def test_chase_compact_order_and_precision() -> None:
    args = chase_arguments(instrument_id=1, side="BUY", quantity="1.000000000000000001")
    assert args == {"iid": 1, "buy": True, "qty": "1.000000000000000001", "po": True, "ro": False}
    args = chase_arguments(
        instrument_id=1,
        side="SELL",
        quantity=1e-8,
        limit_price="1.000000000000000001",
        max_distance="0",
        max_distance_bps=1000,
        post_only=False,
        reduce_only=True,
        client_order_id="a" * 32,
    )
    assert args["c"] == "a" * 32 and args["qty"] == "0.00000001"


@pytest.mark.parametrize(
    "invalid",
    [
        {"quantity": "0"},
        {"quantity": "NaN"},
        {"quantity": "1e-29"},
        {"quantity": "79228162514264337593543950336"},
        {"limit_price": "-1"},
        {"max_distance": "1", "max_distance_bps": 5},
        {"max_distance_bps": 0},
        {"max_distance_bps": 1001},
        {"max_distance_bps": True},
        {"post_only": 1},
        {"instrument_id": 2**32},
        {"side": "buy"},
        {"client_order_id": "a" * 33},
    ],
)
def test_invalid_chase_input(invalid: dict[str, object]) -> None:
    with pytest.raises(UserInputError):
        chase_arguments(**({"instrument_id": 1, "side": "BUY", "quantity": "1"} | invalid))  # type: ignore[arg-type]


def test_chase_models() -> None:
    raw = dict(
        chid=2**53 - 1,
        iid=1,
        buy=True,
        qty="1.000000000000000001",
        fill="0",
        lim="0",
        max_dist="0",
        max_dist_bps=50,
        po=True,
        ro=False,
        reference_price="100.000000000000000001",
        reprices=3,
        post_only_rejections=0,
        cts=1767225600000,
        oid=42,
    )
    chase = PerpsChase.parse_response(raw)
    assert chase.quantity == Decimal("1.000000000000000001")
    assert chase.reference_price == Decimal("100.000000000000000001")
    assert chase.created_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert chase.order_id == 42
    assert chase.chase_id == 2**53 - 1
    for invalid in [0, -1, 1.5, True, 2**64]:
        with pytest.raises(UnexpectedResponseError):
            PerpsChase.parse_response(raw | {"chid": invalid})

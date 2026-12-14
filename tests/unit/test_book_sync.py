"""Unit tests for MarketBookSync."""

from __future__ import annotations

from decimal import Decimal

from polymarket.models.clob.market_events import MarketPriceChangePayload, PriceChange
from polymarket.models.clob.order_book import OrderBook, OrderBookLevel, OrderBookSequence
from polymarket.streams import BookSyncResult, BookSyncResyncReason, MarketBookSync

_EPOCH_1 = "01950f4b-8b1e-7a00-8000-000000000001"
_EPOCH_2 = "01950f4b-8b1e-7a00-8000-000000000002"
_MARKET = "0x" + "ab" * 32


def _snapshot(
    asset_id: str,
    *,
    bids: tuple[tuple[str, str], ...] = (),
    asks: tuple[tuple[str, str], ...] = (),
    epoch: str | None = _EPOCH_1,
    seq: int | None = 0,
) -> OrderBook:
    payload: dict[str, object] = {
        "market": _MARKET,
        "asset_id": asset_id,
        "bids": [{"price": p, "size": s} for p, s in bids],
        "asks": [{"price": p, "size": s} for p, s in asks],
        "min_order_size": "5",
        "tick_size": "0.01",
        "neg_risk": False,
    }
    if epoch is not None and seq is not None:
        payload["epoch"] = epoch
        payload["seq"] = seq
    return OrderBook.model_validate(payload)


def _price_change(*entries: tuple[str, str, str, str, str, int]) -> MarketPriceChangePayload:
    changes = tuple(
        PriceChange.model_validate(
            {
                "asset_id": asset_id,
                "side": side,
                "price": price,
                "size": size,
                "epoch": epoch,
                "seq": seq,
            }
        )
        for asset_id, side, price, size, epoch, seq in entries
    )
    return MarketPriceChangePayload.model_validate(
        {"market": _MARKET, "price_changes": [c.model_dump() for c in changes]}
    )


def test_quiet_market_starts_at_seq_zero_and_advances_mirror_pair() -> None:
    sync = MarketBookSync()
    assert sync.apply_snapshot(_snapshot("111", seq=0)) == BookSyncResult(
        kind="applied", sequence=OrderBookSequence(epoch=_EPOCH_1, value=0)
    )
    res = sync.apply_price_change(
        _price_change(
            ("111", "BUY", "0.45", "10", _EPOCH_1, 1),
            ("222", "SELL", "0.55", "10", _EPOCH_1, 1),
        )
    )
    assert res == BookSyncResult(
        kind="applied", sequence=OrderBookSequence(epoch=_EPOCH_1, value=1)
    )
    assert sync.get_book("111") == (
        (OrderBookLevel(price=Decimal("0.45"), size=Decimal("10")),),
        (),
    )
    assert sync.get_book("222") == (
        (),
        (OrderBookLevel(price=Decimal("0.55"), size=Decimal("10")),),
    )


def test_buffers_drops_stale_and_replays_contiguous() -> None:
    sync = MarketBookSync()
    assert sync.apply_price_change(
        _price_change(("111", "BUY", "0.40", "5", _EPOCH_1, 9))
    ) == BookSyncResult(kind="buffered")
    assert sync.apply_price_change(
        _price_change(("111", "BUY", "0.45", "12", _EPOCH_1, 11))
    ) == BookSyncResult(kind="buffered")

    res = sync.apply_snapshot(_snapshot("111", bids=(("0.40", "8"),), seq=10))
    assert res == BookSyncResult(
        kind="applied", sequence=OrderBookSequence(epoch=_EPOCH_1, value=11)
    )
    assert sync.get_book("111") == (
        (
            OrderBookLevel(price=Decimal("0.40"), size=Decimal("8")),
            OrderBookLevel(price=Decimal("0.45"), size=Decimal("12")),
        ),
        (),
    )


def test_snapshot_lagged_requests_resync() -> None:
    sync = MarketBookSync()
    sync.apply_price_change(_price_change(("111", "BUY", "0.50", "5", _EPOCH_1, 12)))
    res = sync.apply_snapshot(_snapshot("111", seq=10))
    assert res == BookSyncResult(kind="resync", reason=BookSyncResyncReason.SNAPSHOT_LAGGED)
    assert not sync.synced


def test_equal_seq_trade_book_and_gap_or_epoch_resync() -> None:
    sync = MarketBookSync()
    sync.apply_snapshot(_snapshot("111", bids=(("0.40", "10"),), seq=5))
    assert sync.apply_snapshot(_snapshot("111", bids=(("0.40", "4"),), seq=5)) == BookSyncResult(
        kind="applied", sequence=OrderBookSequence(epoch=_EPOCH_1, value=5)
    )
    assert sync.apply_price_change(
        _price_change(("111", "BUY", "0.40", "0", _EPOCH_1, 7))
    ) == BookSyncResult(kind="resync", reason=BookSyncResyncReason.SEQUENCE_GAP)

    sync.apply_snapshot(_snapshot("111", seq=7))
    assert sync.apply_price_change(
        _price_change(("111", "BUY", "0.41", "2", _EPOCH_2, 1))
    ) == BookSyncResult(kind="resync", reason=BookSyncResyncReason.EPOCH_CHANGED)

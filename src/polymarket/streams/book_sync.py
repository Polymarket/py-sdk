"""Synchronize L2 order books from REST/WS snapshots and ``price_change`` deltas."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from polymarket.models.clob.market_events import (
    MarketBookPayload,
    MarketPriceChangePayload,
    PriceChange,
)
from polymarket.models.clob.order_book import OrderBook, OrderBookLevel, OrderBookSequence


class BookSyncResyncReason(StrEnum):
    SNAPSHOT_LAGGED = "snapshot_lagged"
    SEQUENCE_GAP = "sequence_gap"
    EPOCH_CHANGED = "epoch_changed"


@dataclass(frozen=True, slots=True)
class BookSyncResult:
    kind: str  # "buffered" | "applied" | "ignored" | "resync"
    sequence: OrderBookSequence | None = None
    reason: BookSyncResyncReason | None = None


class MarketBookSync:
    """Synchronizes L2 books for one market using ``(epoch, seq)`` without legacy hashes."""

    def __init__(self) -> None:
        self._books: dict[str, tuple[dict[Decimal, Decimal], dict[Decimal, Decimal]]] = {}
        self._buffer: list[tuple[PriceChange, ...]] = []
        self._sequence: OrderBookSequence | None = None
        self._synced = False

    @property
    def sequence(self) -> OrderBookSequence | None:
        return self._sequence

    @property
    def synced(self) -> bool:
        return self._synced

    def get_book(
        self, asset_id: str
    ) -> tuple[tuple[OrderBookLevel, ...], tuple[OrderBookLevel, ...]] | None:
        """Return ``(bids, asks)`` for ``asset_id`` if known."""
        book = self._books.get(asset_id)
        if book is None:
            return None
        bids, asks = book
        return (
            tuple(OrderBookLevel(price=p, size=s) for p, s in sorted(bids.items())),
            tuple(OrderBookLevel(price=p, size=s) for p, s in sorted(asks.items(), reverse=True)),
        )

    def reset(self) -> None:
        """Clear local book state before resubscribing for a fresh snapshot."""
        self._books.clear()
        self._buffer.clear()
        self._sequence = None
        self._synced = False

    def apply_snapshot(self, snapshot: OrderBook | MarketBookPayload) -> BookSyncResult:
        """Apply an initial, REST, or trade-emitted ``book`` snapshot."""
        seq = snapshot.sequence

        if seq is None:
            self._replace_levels(snapshot)
            self._synced = True
            return BookSyncResult(kind="applied", sequence=self._sequence)

        if self._synced and self._sequence is not None:
            if self._sequence.epoch == seq.epoch and seq.value < self._sequence.value:
                return BookSyncResult(kind="ignored", sequence=self._sequence)
            self._replace_levels(snapshot)
            self._sequence = seq
            return BookSyncResult(kind="applied", sequence=self._sequence)

        self._replace_levels(snapshot)
        self._sequence = seq
        self._synced = True

        pending = self._buffer
        self._buffer = []
        for batch in pending:
            result = self._apply_batch(batch, draining_buffer=True)
            if result.kind == "resync":
                return result
        return BookSyncResult(kind="applied", sequence=self._sequence)

    def apply_price_change(self, payload: MarketPriceChangePayload) -> BookSyncResult:
        """Buffer or apply a ``price_change`` payload."""
        if not payload.price_changes:
            return BookSyncResult(kind="ignored", sequence=self._sequence)
        if not self._synced:
            self._buffer.append(payload.price_changes)
            return BookSyncResult(kind="buffered")
        return self._apply_batch(payload.price_changes, draining_buffer=False)

    def _apply_batch(
        self, changes: tuple[PriceChange, ...], *, draining_buffer: bool
    ) -> BookSyncResult:
        for seq, group in _group_by_sequence(changes):
            if seq is not None and self._sequence is not None:
                if seq.epoch != self._sequence.epoch:
                    self._synced = False
                    return BookSyncResult(kind="resync", reason=BookSyncResyncReason.EPOCH_CHANGED)
                if seq.value <= self._sequence.value:
                    continue
                if seq.value != self._sequence.value + 1:
                    self._synced = False
                    return BookSyncResult(
                        kind="resync",
                        reason=(
                            BookSyncResyncReason.SNAPSHOT_LAGGED
                            if draining_buffer
                            else BookSyncResyncReason.SEQUENCE_GAP
                        ),
                    )
                self._sequence = seq
            elif seq is not None:
                self._sequence = seq

            for change in group:
                self._apply_level(change)

        return BookSyncResult(kind="applied", sequence=self._sequence)

    def _replace_levels(self, snapshot: OrderBook | MarketBookPayload) -> None:
        bids = {lvl.price: lvl.size for lvl in snapshot.bids if lvl.size > 0}
        asks = {lvl.price: lvl.size for lvl in snapshot.asks if lvl.size > 0}
        self._books[snapshot.asset_id] = (bids, asks)

    def _apply_level(self, change: PriceChange) -> None:
        book = self._books.setdefault(change.asset_id, ({}, {}))
        levels = book[0] if change.side == "BUY" else book[1]
        if change.size <= 0:
            levels.pop(change.price, None)
        else:
            levels[change.price] = change.size


def _group_by_sequence(
    changes: tuple[PriceChange, ...],
) -> list[tuple[OrderBookSequence | None, list[PriceChange]]]:
    groups: list[tuple[OrderBookSequence | None, list[PriceChange]]] = []
    for change in changes:
        if groups and groups[-1][0] == change.sequence:
            groups[-1][1].append(change)
        else:
            groups.append((change.sequence, [change]))
    return groups


__all__ = ["BookSyncResult", "BookSyncResyncReason", "MarketBookSync"]

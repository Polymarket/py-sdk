from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, cast

from pydantic import AliasChoices, Field, computed_field, field_validator, model_validator

from polymarket._frames_bridge import frames_func as _frames_func
from polymarket.models._validators import parse_decimal_string
from polymarket.models.base import BaseModel
from polymarket.models.clob._validators import (
    _parse_epoch_ms_timestamp,  # pyright: ignore[reportPrivateUsage]
    parse_order_book_hash,
)
from polymarket.models.types import ClobAssetId, ConditionId

_DecimalMode = Literal["decimal", "float"]


class OrderBookSequence(BaseModel):
    """Position of an order book update in its update stream.

    Each level update advances ``value`` by one within the same ``epoch``. A book
    snapshot reports the latest ``value`` it reflects, or ``0`` before the first
    level update. A different ``epoch`` or a skipped ``value`` means updates were
    missed; resubscribe to get a fresh snapshot.

    Both outcome tokens of a market share one counter, so a level update carries
    the same ``value`` on each token's book. Track the sequence per asset. The
    first snapshot after subscribing may not carry a sequence; start checking from
    the first one that does.
    """

    epoch: str
    """Identifier of the update stream. A new epoch restarts the counter."""
    value: int
    """Number of level updates in the stream up to and including this one."""


def _parse_sequence_value(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _lift_order_book_sequence(data: object) -> object:
    if not isinstance(data, dict):
        return data
    fields = dict(cast(dict[str, object], data))
    # A frame can carry its own top-level ``sequence`` counter; only ``epoch`` and
    # ``seq`` give the book position.
    if not isinstance(fields.get("sequence"), (dict, OrderBookSequence)):
        fields.pop("sequence", None)
    epoch = fields.pop("epoch", None)
    value = _parse_sequence_value(fields.pop("seq", None))
    # The sequence is optional metadata: a malformed or missing field leaves it
    # ``None`` instead of failing the book or price change that carries it.
    if isinstance(epoch, str) and epoch and value is not None:
        fields["sequence"] = {"epoch": epoch, "value": value}
    return fields


class OrderBookLevel(BaseModel):
    price: Decimal
    size: Decimal

    @field_validator("price", "size", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return parse_decimal_string(value)


class OrderBook(BaseModel):
    market: ConditionId = Field(
        description="Deprecated: use condition_id. Retained for backward compatibility."
    )
    condition_id: ConditionId = Field(
        validation_alias="market",
        description="Condition ID for the market represented by this order book.",
    )
    asset_id: ClobAssetId = Field(validation_alias=AliasChoices("asset_id", "token_id"))
    timestamp: datetime | None = None
    bids: tuple[OrderBookLevel, ...]
    """Ascending price order, lowest bid first."""
    asks: tuple[OrderBookLevel, ...]
    """Descending price order, highest ask first."""
    min_order_size: Decimal
    tick_size: Decimal
    neg_risk: bool
    last_trade_price: Decimal | None = None
    hash: str | None = None
    """Legacy book hash, ``None`` when the venue does not provide one. To detect
    missed updates on the market stream, use the ``sequence`` of book events and
    price changes."""
    sequence: OrderBookSequence | None = None
    """Position of this snapshot in the book's update stream, when provided."""

    @computed_field
    @property
    def token_id(self) -> ClobAssetId:
        """Deprecated alias for :attr:`asset_id`."""

        return self.asset_id

    @model_validator(mode="before")
    @classmethod
    def _lift_sequence(cls, data: object) -> object:
        return _lift_order_book_sequence(data)

    @field_validator("timestamp", mode="before")
    @classmethod
    def _parse_timestamp(cls, value: object) -> object:
        return _parse_epoch_ms_timestamp(value)

    @field_validator("hash", mode="before")
    @classmethod
    def _parse_hash(cls, value: object) -> object:
        return parse_order_book_hash(value)

    @field_validator("min_order_size", "tick_size", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return parse_decimal_string(value)

    @field_validator("last_trade_price", mode="before")
    @classmethod
    def _parse_last_trade_price(cls, value: object) -> object:
        return parse_decimal_string(None if value == "" else value)

    def _repr_html_(self) -> str:
        from polymarket._jupyter import card, safe_html_repr, truncate_mid

        @safe_html_repr
        def render(self: OrderBook) -> str:
            best_bid = self.bids[-1].price if self.bids else None
            best_ask = self.asks[-1].price if self.asks else None
            spread = best_ask - best_bid if best_bid is not None and best_ask is not None else None
            title = (
                f"OrderBook  ·  {truncate_mid(self.market)}  ·  asset {truncate_mid(self.asset_id)}"
            )
            rows: list[tuple[str, str]] = [
                (
                    "bid / ask",
                    f"{best_bid if best_bid is not None else '—'} / "
                    f"{best_ask if best_ask is not None else '—'}",
                ),
                ("spread", str(spread) if spread is not None else "—"),
                ("depth", f"{len(self.bids)} bids / {len(self.asks)} asks"),
            ]
            if self.timestamp is not None:
                rows.append(("timestamp", self.timestamp.isoformat()))
            return card(title, rows=rows, hint="Call .to_pandas() for level data.")

        return render(self)

    def to_arrow(self) -> Any:
        """Flatten this book into ``[side, level, price, size]`` rows."""
        return _frames_func("to_arrow")(self)

    def to_pandas(
        self,
        *,
        decimal: _DecimalMode = "decimal",
        explode: Sequence[str] | None = None,
    ) -> Any:
        return _frames_func("to_pandas")(self, decimal=decimal, explode=explode)

    def to_polars(
        self,
        *,
        explode: Sequence[str] | None = None,
    ) -> Any:
        return _frames_func("to_polars")(self, explode=explode)


__all__ = ["OrderBook", "OrderBookLevel", "OrderBookSequence"]

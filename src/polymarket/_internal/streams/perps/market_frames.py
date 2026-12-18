"""Decode the six retail market feeds at their advertised instrument precision."""

from decimal import Decimal
from typing import Annotated, Any, Literal, cast

from pydantic import BeforeValidator, Field, TypeAdapter

from polymarket.models.base import BaseModel
from polymarket.models.perps._validators import parse_uint64
from polymarket.models.perps.events import PerpsMarketEvent

UInt64 = Annotated[int, BeforeValidator(parse_uint64)]
Int64 = Annotated[int, Field(ge=-(2**63), lt=2**63)]
Int128 = Annotated[int, Field(ge=-(2**127), lt=2**127)]
UInt128 = Annotated[int, Field(ge=0, lt=2**128)]
StrictBool = Annotated[bool, Field(strict=True)]
_EVENTS: TypeAdapter[PerpsMarketEvent] = TypeAdapter(PerpsMarketEvent)


class InstrumentScale(BaseModel):
    instrument_id: int
    price_decimals: int = Field(ge=0, le=255, strict=True)
    quantity_decimals: int = Field(ge=0, le=255, strict=True)

    def price(self, ticks: int) -> Decimal:
        return Decimal(f"{ticks}e-{self.price_decimals}")

    def quantity(self, lots: int) -> Decimal:
        return Decimal(f"{lots}e-{self.quantity_decimals}")


class _Publication(BaseModel):
    unix_ns: UInt64


class _Native(BaseModel):
    schema_version: Literal[0] = Field(alias="schema")
    wal_identity: UInt64
    market: int
    seq: UInt64
    publication_tick: _Publication | None = None


class _Book(_Native):
    depth: Literal[20]
    bids: list[tuple[Int64, UInt64]]
    asks: list[tuple[Int64, UInt64]]


class _Trades(_Native):
    omitted: UInt64
    trades: list[
        tuple[UInt64, StrictBool, UInt64, UInt64, Int128, list[tuple[UInt64, UInt64, Int128]]]
    ]


class _Candles(_Native):
    ts: int
    ets: int | None
    status: Literal["ready", "pending"]
    interval: str
    candles: list[tuple[UInt64, Int64, Int64, Int64, Int64, UInt128, UInt128, StrictBool]]


def parse_market_frame(raw: object, scales: dict[int, InstrumentScale]) -> PerpsMarketEvent | None:
    if not isinstance(raw, dict):
        return None
    row = cast(dict[str, Any], raw)
    kind = row.get("type")
    if row.get("schema") != 0:
        return None
    parse_uint64(row["wal_identity"])
    if kind in ("bbo", "tickers", "statistics"):
        payload = row["data"]
        iid = payload["iid"]
        if row["ch"] != f"{kind}::{iid}" or row.get("market", iid) != iid:
            raise ValueError("market does not match selector")
        return _EVENTS.validate_python(
            {
                "type": {"bbo": "bbo", "tickers": "ticker", "statistics": "statistic"}[kind],
                "channel": row["ch"],
                "timestamp": row["ts"],
                "event_timestamp": row["ets"],
                "sequence": parse_uint64(row["sq"]),
                "payload": payload,
            }
        )
    if kind not in ("trades", "book_snapshot", "candle"):
        return None
    scale = scales[row["market"]]
    event: dict[str, Any] = {"event_timestamp": None, "timestamp": None}
    if kind == "book_snapshot":
        book = _Book.model_validate(row)

        def levels(rows: list[tuple[int, int]]) -> list[tuple[Decimal, Decimal]]:
            return [(scale.price(price), scale.quantity(quantity)) for price, quantity in rows]

        event.update(
            type="book",
            channel=f"book::{book.market}",
            payload={
                "instrument_id": book.market,
                "bids": levels(book.bids),
                "asks": levels(book.asks),
            },
        )
        frame = book
    elif kind == "trades":
        trades = _Trades.model_validate(row)
        fills: list[dict[str, Any]] = []
        for _, buy, ns, _, _, legs in trades.trades:
            for trade_id, lots, value in legs:
                if not lots or value % lots:
                    raise ValueError("execution price must be an integral tick")
                fills.append(
                    {
                        "trade_id": trade_id,
                        "instrument_id": trades.market,
                        "side": "long" if buy else "short",
                        "timestamp": ns // 1_000_000,
                        "price": scale.price(value // lots),
                        "quantity": scale.quantity(lots),
                    }
                )
        event.update(
            type="trade", channel=f"trades::{trades.market}", omitted=trades.omitted, payload=fills
        )
        frame = trades
    else:
        bars = _Candles.model_validate(row)
        event.update(
            type="candle",
            channel=f"klines::{bars.market}::{bars.interval}",
            timestamp=bars.ts,
            event_timestamp=bars.ets,
            status=bars.status,
            payload={
                "instrument_id": bars.market,
                "interval": bars.interval,
                "candles": [
                    {
                        "timestamp": ns // 1_000_000,
                        "open": scale.price(o),
                        "high": scale.price(h),
                        "low": scale.price(lo),
                        "close": scale.price(c),
                        "volume": scale.quantity(v),
                        "trades": count,
                        "closed": closed,
                    }
                    for ns, o, h, lo, c, v, count, closed in bars.candles
                ],
            },
        )
        frame = bars
    if kind != "candle" and frame.publication_tick:
        event["timestamp"] = frame.publication_tick.unix_ns // 1_000_000
    return _EVENTS.validate_python({**event, "sequence": frame.seq})

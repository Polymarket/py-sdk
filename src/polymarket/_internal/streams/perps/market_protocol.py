from collections.abc import Callable, Iterable
from typing import Any

from polymarket.models.perps.events import (
    PerpsMarketEvent,
    PerpsTradeEvent,
)
from polymarket.streams._specs import (
    PerpsBboSpec,
    PerpsBookSpec,
    PerpsCandlesSpec,
    PerpsSpec,
    PerpsStatisticsSpec,
    PerpsTickersSpec,
    PerpsTradesSpec,
)

PerpsServerState = frozenset[str]
"""Set of upstream channel names derived from active subscriptions."""


def channel_for(spec: PerpsSpec) -> str:
    if isinstance(spec, PerpsTradesSpec):
        return f"trades::{spec.instrument_id}"
    if isinstance(spec, PerpsBboSpec):
        return f"bbo::{spec.instrument_id}"
    if isinstance(spec, PerpsBookSpec):
        return f"book::{spec.instrument_id}"
    if isinstance(spec, PerpsCandlesSpec):
        return f"candles::{spec.instrument_id}::{spec.interval}"
    if isinstance(spec, PerpsTickersSpec):
        return "tickers::all" if spec.instrument_id is None else f"tickers::{spec.instrument_id}"
    return "statistics::all" if spec.instrument_id is None else f"statistics::{spec.instrument_id}"


def derive_state(specs: Iterable[PerpsSpec]) -> PerpsServerState:
    return frozenset(channel_for(spec) for spec in specs)


def build_channel_frame(*, request_id: int, operation: str, channel: str) -> dict[str, Any]:
    name, market, *interval = channel.split("::")
    frame: dict[str, Any] = {"op": operation, "request_id": request_id}
    if name == "book" or market == "all":
        frame["channel"] = channel
    else:
        frame.update(channel=name, market=int(market))
        if interval:
            frame["interval"] = interval[0]
    return frame


def diff_channels(before: PerpsServerState, after: PerpsServerState) -> tuple[list[str], list[str]]:
    added = sorted(after - before)
    removed = sorted(before - after)
    return added, removed


def match_for(spec: PerpsSpec) -> Callable[[PerpsMarketEvent], bool]:
    if isinstance(spec, PerpsTradesSpec):
        channel = channel_for(spec)

        def matches_trades(event: PerpsMarketEvent) -> bool:
            return event.topic == "perps.trades" and event.channel == channel

        return matches_trades
    if isinstance(spec, PerpsCandlesSpec):
        instrument_id = spec.instrument_id
        interval = spec.interval

        def matches_candles(event: PerpsMarketEvent) -> bool:
            return (
                event.topic == "perps.candles"
                and event.payload.instrument_id == instrument_id
                and event.payload.interval == interval
            )

        return matches_candles
    if isinstance(spec, PerpsTickersSpec | PerpsStatisticsSpec):
        topic = spec.topic
        optional_id = spec.instrument_id

        def matches_optional(event: PerpsMarketEvent) -> bool:
            return (
                not isinstance(event, PerpsTradeEvent)
                and event.topic == topic
                and (optional_id is None or event.payload.instrument_id == optional_id)
            )

        return matches_optional
    topic = spec.topic
    instrument_id = spec.instrument_id

    def matches(event: PerpsMarketEvent) -> bool:
        return (
            not isinstance(event, PerpsTradeEvent)
            and event.topic == topic
            and event.payload.instrument_id == instrument_id
        )

    return matches

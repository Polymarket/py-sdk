# pyright: reportPrivateUsage=false
"""Perps market data stream manager tests against a local WebSocket server."""

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from websockets import Subprotocol
from websockets.asyncio.server import ServerConnection, serve

from polymarket._internal.streams.perps.market import PerpsMarketStreamManager
from polymarket._internal.streams.perps.market_protocol import derive_state
from polymarket.clients._transport import AsyncTransport
from polymarket.models.perps.events import PerpsBookEvent, PerpsTradeEvent
from polymarket.streams._specs import (
    PerpsBookSpec,
    PerpsCandlesSpec,
    PerpsStatisticsSpec,
    PerpsTickersSpec,
    PerpsTradesSpec,
)

Handler = Callable[[ServerConnection], Awaitable[None]]


@asynccontextmanager
async def ws_server(handler: Handler) -> AsyncGenerator[str, None]:
    server = await serve(
        handler, host="127.0.0.1", port=0, subprotocols=[Subprotocol("matchbox-push-v0")]
    )
    try:
        port = next(iter(server.sockets)).getsockname()[1]
        yield f"ws://127.0.0.1:{port}"
    finally:
        server.close()
        await server.wait_closed()


def _is_ping(raw: str | bytes) -> bool:
    with contextlib.suppress(Exception):
        return json.loads(raw).get("id") == 0
    return False


def manager_for(url: str) -> PerpsMarketStreamManager:
    def catalog(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/info/instruments"
        return httpx.Response(
            200,
            json=[
                {
                    "instrument_id": int(request.url.params["instrument_id"]),
                    "price_decimals": 3,
                    "quantity_decimals": 2,
                }
            ],
        )

    api = AsyncTransport(
        base_url="https://perps.test",
        client=httpx.AsyncClient(
            base_url="https://perps.test", transport=httpx.MockTransport(catalog)
        ),
    )
    return PerpsMarketStreamManager(url=url, api=api)


def _book_frame(instrument_id: int) -> dict[str, Any]:
    return {
        "type": "book_snapshot",
        "schema": 0,
        "wal_identity": "1",
        "seq": "1",
        "market": instrument_id,
        "depth": 20,
        "bids": [["12345", "1000"]],
        "asks": [["12346", "400"]],
    }


def _trade_frame(instrument_id: int, *, sequence: int = 2) -> dict[str, Any]:
    return {
        "type": "trades",
        "schema": 0,
        "wal_identity": "1",
        "seq": str(sequence),
        "market": instrument_id,
        "omitted": "0",
        "trades": [
            [
                "1",
                True,
                "1751500000000000000",
                "0",
                "100",
                [["9", "1", "12345"], ["10", "2", "24690"]],
            ]
        ],
    }


def test_batched_trade_frame_yields_one_event_and_routes_by_channel() -> None:
    async def handler(ws: ServerConnection) -> None:
        async for raw in ws:
            if _is_ping(raw):
                continue
            frame = json.loads(raw)
            if frame["op"] == "subscribe":
                await ws.send(json.dumps(_trade_frame(8)))
                await ws.send(json.dumps(_trade_frame(7)))

    async def run() -> None:
        async with ws_server(handler) as url:
            manager = manager_for(url)
            try:
                handle = await manager.subscribe(PerpsTradesSpec(instrument_id=7))
                async with handle:
                    event = await asyncio.wait_for(handle.__anext__(), timeout=5.0)
                    assert isinstance(event, PerpsTradeEvent)
                    assert event.channel == "trades::7"
                    assert event.sequence == 2
                    assert [trade.trade_id for trade in event.payload] == [9, 10]
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(handle.__anext__(), timeout=0.1)
            finally:
                await manager.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15.0))


def test_derive_state_preserves_exact_selectors() -> None:
    state = derive_state(
        [
            PerpsTradesSpec(instrument_id=1),
            PerpsBookSpec(instrument_id=1),
            PerpsCandlesSpec(instrument_id=2, interval="1m"),
            PerpsTickersSpec(instrument_id=3),
            PerpsTickersSpec(),
            PerpsStatisticsSpec(instrument_id=4),
        ]
    )
    assert state == frozenset(
        {"trades::1", "book::1", "candles::2::1m", "tickers::3", "tickers::all", "statistics::4"}
    )


def test_subscribe_sends_channel_frame_and_routes_matching_events() -> None:
    received: list[dict[str, Any]] = []

    async def handler(ws: ServerConnection) -> None:
        async for raw in ws:
            if _is_ping(raw):
                continue
            frame = json.loads(raw)
            received.append(frame)
            if frame["op"] == "subscribe":
                await ws.send(
                    json.dumps(
                        {
                            "type": "selector",
                            "schema": 0,
                            "request_id": frame["request_id"],
                            "coverage": [{"coverage": "local"}],
                        }
                    )
                )
                await ws.send(json.dumps(_book_frame(7)))
                await ws.send(json.dumps(_book_frame(8)))
                await ws.send(json.dumps(_trade_frame(7)))

    async def run() -> None:
        async with ws_server(handler) as url:
            manager = manager_for(url)
            try:
                handle = await manager.subscribe(PerpsBookSpec(instrument_id=7))
                async with handle:
                    event = await asyncio.wait_for(handle.__anext__(), timeout=5.0)
                    assert isinstance(event, PerpsBookEvent)
                    assert event.payload.instrument_id == 7
                    assert str(event.payload.bids[0].price) == "12.345"
                    assert event.timestamp is None
            finally:
                await manager.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15.0))
    assert received[0]["op"] == "subscribe"
    assert received[0]["channel"] == "book::7"


def test_closing_one_handle_unsubscribes_only_its_channels() -> None:
    received: list[dict[str, Any]] = []

    async def handler(ws: ServerConnection) -> None:
        async for raw in ws:
            if _is_ping(raw):
                continue
            frame = json.loads(raw)
            received.append(frame)

    async def run() -> None:
        async with ws_server(handler) as url:
            manager = manager_for(url)
            try:
                book = await manager.subscribe(PerpsBookSpec(instrument_id=7))
                trades = await manager.subscribe(PerpsTradesSpec(instrument_id=7))
                await asyncio.sleep(0.05)
                await trades.close()
                await asyncio.sleep(0.05)
                await book.close()
            finally:
                await manager.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15.0))
    assert received[0] == {"request_id": 1, "op": "subscribe", "channel": "book::7"}
    assert received[1] == {"request_id": 2, "op": "subscribe", "channel": "trades", "market": 7}
    assert received[2] == {"request_id": 3, "op": "unsubscribe", "channel": "trades", "market": 7}


def test_overlapping_subscriptions_deduplicate_channels() -> None:
    received: list[dict[str, Any]] = []
    fanout: list[PerpsTradeEvent] = []

    async def handler(ws: ServerConnection) -> None:
        async for raw in ws:
            if _is_ping(raw):
                continue
            frame = json.loads(raw)
            received.append(frame)
            if frame["op"] == "subscribe":
                await ws.send(json.dumps(_trade_frame(7)))

    async def run() -> None:
        async with ws_server(handler) as url:
            manager = manager_for(url)
            try:
                first = await manager.subscribe(PerpsTradesSpec(instrument_id=7))
                second = await manager.subscribe(PerpsTradesSpec(instrument_id=7))
                async with first, second:
                    event_one = await asyncio.wait_for(first.__anext__(), timeout=5.0)
                    event_two = await asyncio.wait_for(second.__anext__(), timeout=5.0)
                    assert isinstance(event_one, PerpsTradeEvent)
                    assert isinstance(event_two, PerpsTradeEvent)
                    fanout.extend([event_one, event_two])
            finally:
                await manager.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15.0))
    # The second overlapping subscription must not resend the channel.
    assert [frame for frame in received if frame["op"] == "subscribe"] == [
        {"request_id": 1, "op": "subscribe", "channel": "trades", "market": 7}
    ]
    assert len(fanout) == 2


def test_reconnect_resubscribes_active_channels() -> None:
    connections = 0
    subscribe_frames: list[dict[str, Any]] = []
    resubscribed = asyncio.Event()

    async def handler(ws: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        if connections == 1:
            raw = await ws.recv()
            subscribe_frames.append(json.loads(raw))
            await ws.close()
            return
        async for raw in ws:
            if _is_ping(raw):
                continue
            subscribe_frames.append(json.loads(raw))
            resubscribed.set()

    async def run() -> None:
        async with ws_server(handler) as url:
            manager = manager_for(url)
            try:
                handle = await manager.subscribe(PerpsBookSpec(instrument_id=7))
                async with handle:
                    await asyncio.wait_for(resubscribed.wait(), timeout=10.0)
            finally:
                await manager.close()

    asyncio.run(asyncio.wait_for(run(), timeout=20.0))
    assert connections == 2
    assert subscribe_frames[-1]["op"] == "subscribe"
    assert subscribe_frames[-1]["channel"] == "book::7"


@pytest.mark.parametrize("close_early", [True, False])
def test_draining_retries_same_handle_unless_closed(close_early: bool) -> None:
    async def run() -> None:
        seen = asyncio.Event()
        commands: list[dict[str, Any]] = []

        async def handler(ws: ServerConnection) -> None:
            async for message in ws:
                commands.append(json.loads(message))
                if len(commands) == 1:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "error",
                                "schema": 0,
                                "code": "draining",
                                "request_id": commands[-1]["request_id"],
                                "retryable": True,
                                "retry_after_ms": 90,
                            }
                        )
                    )
                    seen.set()
                else:
                    await ws.send(json.dumps(_book_frame(7)))

        async with ws_server(handler) as url, manager_for(url) as manager:
            handle = await manager.subscribe(PerpsBookSpec(instrument_id=7))
            await seen.wait()
            if close_early:
                await handle.close()
                await asyncio.sleep(0.15)
                assert len(commands) == 1
            else:
                start = asyncio.get_running_loop().time()
                event = await asyncio.wait_for(anext(handle), 1)
                assert event.topic == "perps.book"
                assert asyncio.get_running_loop().time() - start >= 0.07
                assert len(commands) == 2 and commands[1]["request_id"] != commands[0]["request_id"]

    asyncio.run(run())

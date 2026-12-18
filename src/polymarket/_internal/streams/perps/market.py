# pyright: reportPrivateUsage=false
import asyncio
import logging
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self, cast

from polymarket._internal.streams.handle import AsyncSubscriptionHandle
from polymarket._internal.streams.perps.market_frames import InstrumentScale, parse_market_frame
from polymarket._internal.streams.perps.market_protocol import (
    PerpsServerState,
    build_channel_frame,
    channel_for,
    derive_state,
    diff_channels,
    match_for,
)
from polymarket._internal.streams.reconnect import ReconnectScheduler
from polymarket._internal.streams.registry import SubscriptionRegistry
from polymarket._internal.ws.connection import AsyncWebSocketConnection, ConnectResult
from polymarket._internal.ws.heartbeat import Heartbeat, NoopHeartbeat
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import TransportError, UnexpectedResponseError
from polymarket.models.perps.events import PerpsMarketEvent
from polymarket.streams._specs import PerpsSpec

DEFAULT_QUEUE_SIZE = 1024


@dataclass
class _Command:
    id: int
    operation: str
    retry: asyncio.TimerHandle | None = None


class PerpsMarketStreamManager:
    """Perps market data WebSocket stream. Multiplexes many subscriptions onto
    one socket and resends the subscribed channels on reconnect."""

    def __init__(
        self,
        *,
        url: str,
        api: AsyncTransport,
        logger: logging.Logger | None = None,
        heartbeat: Heartbeat | None = None,
        queue_size: int = DEFAULT_QUEUE_SIZE,
    ) -> None:
        if queue_size <= 0:
            raise ValueError("queue_size must be positive")
        self._url = url
        self._api = api
        self._commands: dict[str, _Command] = {}
        self._scales: dict[int, InstrumentScale] = {}
        self._controls: set[asyncio.Task[None]] = set()
        self._logger = logger or logging.getLogger("polymarket.streams.perps.market")
        self._heartbeat: Heartbeat = heartbeat or NoopHeartbeat()
        self._queue_size = queue_size
        self._connection = AsyncWebSocketConnection(heartbeat=self._heartbeat, logger=self._logger)
        self._registry: SubscriptionRegistry[PerpsSpec, PerpsMarketEvent, PerpsServerState] = (
            SubscriptionRegistry(derive_state=derive_state, logger=self._logger)
        )
        self._scheduler = ReconnectScheduler(logger=self._logger)
        self._send_lock = asyncio.Lock()
        self._next_request_id = 1
        self._closed = False
        self._dropped_events = 0

    @property
    def is_open(self) -> bool:
        return self._connection.is_open

    @property
    def dropped_events(self) -> int:
        return self._dropped_events

    async def subscribe(self, spec: PerpsSpec) -> AsyncSubscriptionHandle[PerpsMarketEvent]:
        if self._closed:
            raise RuntimeError("PerpsMarketStreamManager is closed")
        handle: AsyncSubscriptionHandle[PerpsMarketEvent] = AsyncSubscriptionHandle(
            queue_size=self._queue_size
        )
        handle._bind_close(self._on_handle_close)

        async with self._send_lock:
            before = self._registry.server_state()
            self._registry.add(sub=spec, matcher=match_for(spec), handle=handle)
            after = self._registry.server_state()
            try:
                result = await self._open_connection()
                if result.reused:
                    added, removed = diff_channels(before, after)
                    await self._send_channel_frames(added, removed)
                else:
                    self._scheduler.cancel_pending()
                    await self._send_subscribe(sorted(after))
            except BaseException:
                self._registry.remove_handle(handle)
                handle._end()
                if self._registry.is_empty and self._connection.is_open:
                    self._scheduler.cancel_pending()
                    try:
                        await self._connection.close()
                    except Exception:
                        self._logger.exception("error closing socket during subscribe rollback")
                raise
        return handle

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._reset()
        await self._scheduler.aclose()
        self._registry.end_all()
        await self._connection.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def _open_connection(self) -> ConnectResult:
        return await self._connection.connect(
            url=self._url,
            subprotocol="matchbox-push-v0",
            on_message=self._on_message,
            on_connection_lost=self._on_socket_connection_lost,
            on_error=self._on_socket_error,
        )

    async def _send_channel_frames(self, added: list[str], removed: list[str]) -> None:
        if added:
            await self._send_subscribe(added)
        if removed:
            await self._send_unsubscribe(removed)

    async def _send_subscribe(self, channels: list[str]) -> None:
        for channel in channels:
            await self._command("subscribe", channel)

    async def _send_unsubscribe(self, channels: list[str]) -> None:
        for channel in channels:
            await self._command("unsubscribe", channel)

    async def _command(self, operation: str, channel: str) -> None:
        old = self._commands.pop(channel, None)
        if old and old.retry:
            old.retry.cancel()
        name, market, *_ = channel.split("::")
        request_id = self._take_request_id()
        if operation != "unsubscribe":
            self._commands[channel] = _Command(request_id, operation)
            if name in ("book", "trades", "candles") and int(market) not in self._scales:
                rows = InstrumentScale.parse_response_list(
                    await self._api.get_json(
                        "/v1/info/instruments", params={"instrument_id": market}
                    )
                )
                scale = next((row for row in rows if row.instrument_id == int(market)), None)
                if scale is None:
                    raise UnexpectedResponseError("Missing Perps instrument precision")
                if self._commands.get(channel) != _Command(request_id, operation):
                    return
                self._scales[scale.instrument_id] = scale
        elif name in ("book", "trades", "candles") and not any(
            active.split("::")[0] in ("book", "trades", "candles")
            and active.split("::")[1] == market
            for active in self._commands
        ):
            self._scales.pop(int(market), None)
        await self._connection.send(
            build_channel_frame(request_id=request_id, operation=operation, channel=channel)
        )

    def _reset(self) -> None:
        for command in self._commands.values():
            if command.retry:
                command.retry.cancel()
        self._commands.clear()
        self._scales.clear()

    def _take_request_id(self) -> int:
        request_id = self._next_request_id
        self._next_request_id += 1
        return request_id

    async def _on_handle_close(self, handle: AsyncSubscriptionHandle[PerpsMarketEvent]) -> None:
        async with self._send_lock:
            before = self._registry.server_state()
            removed = self._registry.remove_handle(handle)
            if not removed:
                return
            if self._registry.is_empty:
                self._reset()
                self._scheduler.cancel_pending()
                await self._connection.close()
                return
            after = self._registry.server_state()
            added_channels, removed_channels = diff_channels(before, after)
            await self._send_channel_frames(added_channels, removed_channels)

    def _on_message(self, raw: object) -> None:
        if not isinstance(raw, dict):
            return
        row = cast(dict[str, Any], raw)
        if row.get("schema") != 0:
            return
        if row.get("type") in ("selector", "error", "redirect", "gap", "resync_required"):
            task = asyncio.create_task(self._control(row))
            self._controls.add(task)
            task.add_done_callback(self._controls.discard)
            return
        try:
            event = parse_market_frame(row, self._scales)
        except (KeyError, ValueError, TypeError, OverflowError):
            self._dropped_events += 1
            return
        if event is not None:
            self._registry.dispatch(event)

    async def _control(self, row: dict[str, Any]) -> None:
        async with self._send_lock:
            if self._closed or not self._connection.is_open:
                return
            if row["type"] == "gap" and row.get("action") == "resubscribe":
                self._reset()
                for channel in self._registry.server_state():
                    await self._resubscribe("resync", channel)
                return
            for channel, command in tuple(self._commands.items()):
                if command.id != row.get("request_id"):
                    continue
                code, delay = row.get("code"), row.get("retry_after_ms")
                if (
                    row["type"] == "error"
                    and code == "draining"
                    and row.get("retryable") is True
                    and type(delay) is int
                    and 0 <= delay <= 2_147_483_647
                ):
                    if command.retry is None:
                        command.retry = asyncio.get_running_loop().call_later(
                            delay / 1000, self._queue_retry, channel, command
                        )
                elif row["type"] == "resync_required":
                    name, market, *_ = channel.split("::")
                    if name in ("book", "trades", "candles"):
                        self._scales.pop(int(market), None)
                        for active in self._registry.server_state():
                            parts = active.split("::")
                            if parts[0] in ("book", "trades", "candles") and parts[1] == market:
                                await self._resubscribe("resync", active)
                    else:
                        await self._resubscribe("resync", channel)
                elif (
                    row["type"] == "redirect"
                    or row["type"] == "selector"
                    and any(r.get("coverage") != "local" for r in row.get("coverage", []))
                    or row["type"] == "error"
                    and code
                    not in ("funding_unavailable", "last_unavailable", "statistics_pending")
                ):
                    await self._fail(
                        channel,
                        UnexpectedResponseError(
                            f"Perps subscription refused ({code or row['type']})"
                        ),
                    )
                return

    async def _fail(self, channel: str, error: Exception) -> None:
        self._registry.end_where(lambda spec: channel_for(spec) == channel, error)
        await self._command("unsubscribe", channel)
        if self._registry.is_empty:
            self._reset()
            self._scheduler.cancel_pending()
            await self._connection.close()

    async def _resubscribe(self, op: str, channel: str) -> None:
        try:
            await self._command(op, channel)
        except Exception as exc:
            await self._fail(channel, exc)

    def _queue_retry(self, channel: str, command: _Command) -> None:
        async def retry() -> None:
            async with self._send_lock:
                if not self._closed and self._commands.get(channel) is command:
                    await self._resubscribe(command.operation, channel)

        task = asyncio.create_task(retry())
        self._controls.add(task)
        task.add_done_callback(self._controls.discard)

    def _on_socket_connection_lost(self, code: int, reason: str) -> None:
        if self._closed:
            return
        self._reset()
        self._scheduler.schedule(
            reconnect=self._reconnect,
            should_reconnect=self._should_reconnect,
        )

    def _on_socket_error(self, exc: BaseException) -> None:
        self._logger.warning("perps market stream reader error: %r", exc)

    def _should_reconnect(self) -> bool:
        return not self._closed and not self._registry.is_empty

    async def _reconnect(self) -> None:
        async with self._send_lock:
            if not self._should_reconnect():
                return
            try:
                result = await self._open_connection()
            except TransportError as exc:
                self._logger.info("perps market stream reconnect failed: %r; rescheduling", exc)
                self._scheduler.schedule(
                    reconnect=self._reconnect,
                    should_reconnect=self._should_reconnect,
                )
                return
            if self._closed:
                await self._connection.close()
                return
            if result.reused:
                return
            self._scheduler.reset()
            state = self._registry.server_state()
            for channel in sorted(state):
                await self._resubscribe("subscribe", channel)

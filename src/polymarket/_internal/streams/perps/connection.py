"""Shared authenticated Perps socket lifecycle."""

from __future__ import annotations

import asyncio
from typing import Any, cast

from polymarket._internal.actions.perps.credentials import RetailCredential
from polymarket._internal.streams.reconnect import ReconnectScheduler
from polymarket._internal.ws.connection import AsyncWebSocketConnection
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import PolymarketError, TransportError, UnexpectedResponseError


class PerpsSocket:
    protocol: str | None = None

    def __init__(self, url: str, key: RetailCredential) -> None:
        self.url = url
        self.key = key
        self.socket = AsyncWebSocketConnection()
        self.scheduler = ReconnectScheduler()
        self.ready = False
        self._receiving = False
        self.closed = False
        self._lock = asyncio.Lock()
        self._pending: set[asyncio.Future[Any]] = set()

    def future(self) -> asyncio.Future[Any]:
        pending = asyncio.get_running_loop().create_future()
        self._pending.add(pending)

        def completed(future: asyncio.Future[Any]) -> None:
            self._pending.discard(future)
            if not future.cancelled():
                future.exception()

        pending.add_done_callback(completed)
        return pending

    async def connect(self) -> None:
        async with self._lock:
            if self.closed:
                raise TransportError("Perps connection closed")
            self._receiving = True
            self.begin()
            try:
                await self.socket.connect(
                    url=self.url,
                    subprotocol=self.protocol,
                    on_message=self._receive,
                    on_error=lambda _: None,
                    on_connection_lost=lambda _code, _reason: self.lost(
                        TransportError("Perps socket disconnected")
                    ),
                )
                await asyncio.wait_for(self.authenticate(), timeout=10)
                if not self._receiving or self.closed:
                    raise TransportError("Perps socket disconnected during authentication")
                self.ready = True
                self.scheduler.reset()
            except BaseException:
                self.ready = False
                self._receiving = False
                for future in self._pending:
                    if not future.done():
                        future.cancel()
                    elif not future.cancelled():
                        future.exception()
                await self.socket.close()
                raise

    def begin(self) -> None:
        pass

    async def authenticate(self) -> None:
        raise NotImplementedError

    def receive(self, frame: dict[str, Any]) -> None:
        raise NotImplementedError

    async def send(self, frame: dict[str, Any]) -> None:
        if not await self.socket.send(frame):
            raise TransportError("Perps socket is unavailable")

    def _receive(self, frame: object) -> None:
        if not self._receiving:
            return
        try:
            if not isinstance(frame, dict):
                raise UnexpectedResponseError("Invalid Perps socket frame")
            self.receive(cast(dict[str, Any], frame))
        except (KeyError, TypeError, ValueError) as exc:
            error = UnexpectedResponseError("Invalid Perps socket frame")
            error.__cause__ = exc
            self.lost(error)
        except PolymarketError as exc:
            self.lost(exc)

    def lost(self, error: Exception) -> None:
        self._receiving = False
        was_ready, self.ready = self.ready, False
        for future in self._pending:
            if not future.done():
                future.set_exception(error)
        if was_ready and not self.closed:
            self.scheduler.schedule(
                reconnect=self._reconnect, should_reconnect=lambda: not self.closed
            )

    async def _reconnect(self) -> None:
        await self.socket.close()
        try:
            await self.connect()
        except Exception:
            self.scheduler.schedule(
                reconnect=self._reconnect, should_reconnect=lambda: not self.closed
            )

    async def close(self) -> None:
        self.closed = True
        self.lost(TransportError("Perps session closed"))
        await self.scheduler.aclose()
        await self.socket.close()


class PerpsOrderEntry(PerpsSocket):
    """Order and strategy writes owned by a single Perps session."""

    async def post(
        self, operation: dict[str, Any], expires_at: int | None, *, batch: bool = False
    ) -> Any:
        raise NotImplementedError

    async def parent(
        self, api: AsyncTransport, operation: str, data: dict[str, Any], expires_at: int | None
    ) -> dict[str, Any]:
        raise NotImplementedError

"""Independent retail order and account socket lifecycles."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from typing import Any, Literal, cast

from polymarket._internal.actions.perps.credentials import RetailCredential
from polymarket._internal.actions.perps.paging import as_json_dict
from polymarket._internal.actions.perps.signing import now_ms
from polymarket._internal.streams.reconnect import ReconnectScheduler
from polymarket._internal.ws.connection import AsyncWebSocketConnection
from polymarket.errors import RequestRejectedError, TransportError, UnexpectedResponseError
from polymarket.models.perps._validators import parse_uint64


class _RetailSocket:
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
                self.ready = True
                self.scheduler.reset()
            except BaseException:
                self.ready = False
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
        except (
            KeyError,
            TypeError,
            ValueError,
            UnexpectedResponseError,
            RequestRejectedError,
        ) as exc:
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


class RetailOrderEntry(_RetailSocket):
    def __init__(self, url: str, key: RetailCredential) -> None:
        super().__init__(url, key)
        self._next_id = 0
        self._receipts: dict[int, asyncio.Future[Any]] = {}

    async def authenticate(self) -> None:
        data = await self._post({"type": "auth"}, None)
        rows = cast(list[object], data) if isinstance(data, list) else [data]
        if not rows or any((as_json_dict(row) or {}).get("status") != "ok" for row in rows):
            raise UnexpectedResponseError("Invalid retail order authentication receipt")

    def receive(self, frame: dict[str, Any]) -> None:
        request_id = frame.get("id")
        if type(request_id) is not int:
            return
        receipt = self._receipts.get(request_id)
        if receipt is not None and not receipt.done():
            receipt.set_result(frame["data"])

    async def post(self, operation: dict[str, Any], expires_at: int | None) -> Any:
        if not self.ready:
            raise TransportError("Perps order entry is unavailable")
        return await self._post(operation, expires_at)

    async def _post(self, operation: dict[str, Any], expires_at: int | None) -> Any:
        self._next_id += 1
        request_id = self._next_id
        encoded = json.dumps(operation, ensure_ascii=False, separators=(",", ":")).encode()
        proof = self.key.write_proof("POST", f"/ws/{operation['type']}", encoded)
        frame = {
            "id": request_id,
            "req": "post",
            "op": operation,
            "authorization": proof,
            "ts": now_ms(),
        }
        if expires_at is not None:
            frame["exp"] = expires_at
        pending = self.future()
        self._receipts[request_id] = pending
        try:
            await self.send(frame)
            data = await asyncio.wait_for(pending, timeout=10)
        except TimeoutError as error:
            raise TransportError("Perps order receipt timed out") from error
        finally:
            self._receipts.pop(request_id, None)
            if not pending.done():
                pending.cancel()
        values = cast(list[Any], data) if isinstance(data, list) else [data]
        refusal = as_json_dict(values[0]) if len(values) == 1 else None
        if (
            refusal is not None
            and refusal.get("status") == "err"
            and not any(k in refusal for k in ("oid", "coid", "instrument_id"))
        ):
            raise RequestRejectedError(
                str(refusal.get("error", "Perps command rejected")), status=200
            )
        return cast(Any, data)


class RetailAccountFeed(_RetailSocket):
    protocol = "matchbox-push-v0-account"

    def __init__(
        self,
        url: str,
        key: RetailCredential,
        *,
        builder_fills: bool,
        publish: Callable[[dict[str, Any]], None],
        resync: Callable[[Literal["sequence_gap", "reconnect"]], None],
    ) -> None:
        super().__init__(url, key)
        self._builder_fills = builder_fills
        self._publish = publish
        self._resync = resync
        self._request = 0
        self._subscription = f"account::{key.credentials.account_id}"
        self._generation: str | None = None
        self._wal: str | None = None
        self._include: list[str] = []
        self._image: dict[str, Any] | None = None
        self._image_seq = 0
        self._frontier = 0

    def lost(self, error: Exception) -> None:
        if self.ready and not self.closed:
            self._resync("reconnect")
        super().lost(error)

    def begin(self) -> None:
        self._generation = None
        self._wal = None
        self._image = None
        self._frontier = 0
        self._image_seq = 0
        self._include = []
        self._request += 1
        self._challenge = self.future()
        self._ack = self.future()

    async def authenticate(self) -> None:
        challenge = await self._challenge
        self._wal = challenge["wal_identity"]
        proof = self.key.account_proof(
            challenge["plane"], challenge["wal_identity"], challenge["nonce"]
        )
        frame: dict[str, Any] = {
            "op": "subscribe",
            "channel": "account",
            "request_id": self._request,
            "authorization": proof,
        }
        if self._builder_fills:
            frame["include"] = ["builder_fills"]
        await self.send(frame)
        await self._ack

    def receive(self, frame: dict[str, Any]) -> None:
        if frame.get("schema") != 0:
            raise UnexpectedResponseError("Unexpected Perps account schema")
        kind = frame["type"]
        if kind == "challenge":
            if (
                self._challenge.done()
                or not re.fullmatch(r"[a-f0-9]{16}", frame["plane"])
                or not re.fullmatch(r"[a-f0-9]{64}", frame["nonce"])
            ):
                raise UnexpectedResponseError("Invalid Perps account challenge")
            self._challenge.set_result(frame)
        elif kind == "subscribed":
            cut = frame["cut"]
            if (
                self._ack.done()
                or self._wal is None
                or cut["wal_identity"] != self._wal
                or frame["request_id"] != self._request
                or frame["subscription_id"] != self._subscription
                or not isinstance(frame["generation_id"], str)
            ):
                raise UnexpectedResponseError("Unexpected account subscription acknowledgement")
            self._generation = frame["generation_id"]
            self._include = frame.get("include", [])
            self._frontier = parse_uint64(cut["seq"])
            self._ack.set_result(None)
            if frame["delivery"] in ("resync", "reconcile"):
                self._resync("sequence_gap")
        elif kind in ("order_lifecycle", "builder_fills", "notification"):
            if (
                self._generation is None
                or frame.get("account") != self.key.credentials.account_id
                or frame.get("subscription_id", self._subscription) != self._subscription
            ):
                raise UnexpectedResponseError("Unexpected Perps account publication")
            if (
                kind in ("notification", "builder_fills")
                and frame.get("subscription_id") != self._subscription
            ):
                raise UnexpectedResponseError("Invalid account publication subscription")
            if kind == "notification":
                self._publish(frame)
                return
            if (
                frame.get("wal_identity") != self._wal
                or frame.get("generation_id") != self._generation
            ):
                raise UnexpectedResponseError("Stale Perps account publication")
            cut = frame.get("record_cut")
            if cut and (cut["wal_identity"] != self._wal or cut["seq"] != frame["seq"]):
                raise UnexpectedResponseError("Inconsistent account record cut")
            if kind == "builder_fills":
                if cut is None:
                    raise UnexpectedResponseError("Missing builder fill record cut")
                if self._builder_fills and "builder_fills" in self._include:
                    self._publish(frame)
                return
            seq = parse_uint64(frame["seq"])
            if frame.get("delivery") == "mark_delta":
                if (
                    self._image is None
                    or self._image_seq < parse_uint64(frame["base_seq"])
                    or seq < self._frontier
                ):
                    raise UnexpectedResponseError("Portfolio delta needs a new snapshot")
                delta = frame["portfolio"]
                positions = {p["market"]: p for p in delta["positions"]}
                if (
                    delta["sequence"] != frame["seq"]
                    or len(positions) != len(delta["positions"])
                    or positions.keys() != {p["market"] for p in self._image["positions"]}
                ):
                    raise UnexpectedResponseError("Incompatible portfolio delta")
                self._image = {
                    **self._image,
                    **delta,
                    "positions": [
                        {**p, **positions[p["market"]]} for p in self._image["positions"]
                    ],
                }
                frame = {**frame, "changes": [{"family": "portfolio", "facts": self._image}]}
            elif frame.get("delivery") == "snapshot":
                self._image = frame.get("portfolio")
                self._image_seq = seq
            else:
                for change in frame.get("changes", []):
                    if change.get("family") == "portfolio":
                        self._image, self._image_seq = change["facts"], seq
            self._publish(frame)
            self._frontier = max(seq, self._frontier)
        elif kind == "gap":
            self._resync("sequence_gap")
            raise UnexpectedResponseError("Account feed requires a new snapshot")
        elif kind in ("error", "account_closed"):
            raise RequestRejectedError("Perps account feed refused the subscription", status=403)

"""Authenticated market-maker gateway and receipt correlation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Annotated, Any

from eth_account.signers.local import LocalAccount
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from polymarket._internal.actions.perps.credentials import RetailCredential
from polymarket._internal.actions.perps.signing import now_ms
from polymarket._internal.streams.perps.connection import PerpsOrderEntry
from polymarket.errors import (
    RequestRejectedError,
    TransportError,
    UnexpectedResponseError,
    UserInputError,
)


class _Challenge(BaseModel):
    model_config = ConfigDict(strict=True)
    challenge: str = Field(pattern=r"^[a-f0-9]{64}$")
    gateway_public_keys: list[Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]] | None = Field(
        default=None, min_length=1, max_length=2
    )


class GatewaySocket(PerpsOrderEntry):
    def __init__(
        self,
        url: str,
        key: RetailCredential,
        *,
        signer: LocalAccount | None,
        cancel_on_disconnect: bool,
        on_terminal: Callable[[Exception], None],
        on_disconnect: Callable[[], None],
    ) -> None:
        super().__init__(url, key)
        self._signer = signer
        self._cancel_on_disconnect = cancel_on_disconnect
        self._on_terminal = on_terminal
        self._on_disconnect = on_disconnect
        self._request_id = 0
        self._generation = 0
        self._control = asyncio.Lock()
        self._requests: dict[int, tuple[asyncio.Future[Any], str | None]] = {}

    def lost(self, error: Exception) -> None:
        if self.ready and not self.closed and self._cancel_on_disconnect:
            self._on_disconnect()
        super().lost(error)

    def begin(self) -> None:
        self._generation += 1
        self._interrupted: dict[int, str | None] = {}
        self._challenge = self.future()
        self._ack = self.future()
        self._hello_sent = False

    async def authenticate(self) -> None:
        challenge: _Challenge = await self._challenge
        if self._ack.done():
            await self._ack
            raise UnexpectedResponseError("Gateway acknowledged before authorization")
        try:
            hello = self.key.market_maker_hello(
                challenge.challenge,
                challenge.gateway_public_keys,
                self._cancel_on_disconnect,
                self._signer,
            )
        except UserInputError as error:
            self._terminate(error)
            raise
        self._signer = None
        self._hello_sent = True
        await self.send(hello)
        await self._ack

    def _terminate(self, error: Exception) -> None:
        self.closed = True
        self.lost(error)
        self._on_terminal(error)

    def receive(self, frame: dict[str, Any]) -> None:
        kind = frame["type"]
        if kind in ("session_epoch_changed", "hello_challenge", "hello_ack") and (
            type(frame.get("version")) is not int or frame["version"] != 1
        ):
            self._terminate(UnexpectedResponseError("Invalid gateway protocol version"))
            return
        if kind == "session_epoch_changed":
            if (
                type(frame.get("lossy")) is not bool
                or type(frame.get("resyncRequired")) is not bool
            ):
                self._terminate(UnexpectedResponseError("Invalid gateway epoch notice"))
            elif frame["lossy"] or frame["resyncRequired"]:
                self._terminate(
                    TransportError("Gateway requires account reconciliation before trading")
                )
            return
        if kind in ("error", "order_rejected"):
            self._refusal(frame)
            return
        if kind == "hello_challenge" and not self._challenge.done():
            try:
                challenge = _Challenge.model_validate(frame)
            except ValidationError as exc:
                raise UnexpectedResponseError("Invalid gateway challenge") from exc
            self._challenge.set_result(challenge)
            return
        if kind == "hello_ack" and self._hello_sent and not self._ack.done():
            if (
                type(frame["account_id"]) is not int
                or frame["account_id"] != self.key.credentials.account_id
                or frame["features"]["cancel_on_disconnect"] is not self._cancel_on_disconnect
            ):
                self._terminate(
                    UnexpectedResponseError("Gateway did not confirm the requested session")
                )
                return
            self._ack.set_result(None)
            return
        if not self._ack.done() or kind in ("hello_challenge", "hello_ack"):
            raise UnexpectedResponseError("Unexpected gateway handshake")
        if kind in ("batch_result", "order_placed"):
            request_id = frame["request_id"]
            if type(request_id) is not int or request_id <= 0:
                raise UnexpectedResponseError("Invalid gateway request ID")
        elif kind in ("parent_accepted", "cancel_all_accepted", "update_margin_accepted"):
            request_id = 0
        else:
            # Lifecycle events come through the authenticated account feed.
            return
        self._interrupted.pop(request_id, None)
        pending = self._requests.get(request_id)
        if pending and not pending[0].done():
            pending[0].set_result(frame)

    def _refusal(self, frame: dict[str, Any]) -> None:
        reason = (
            frame.get("code") or frame.get("reason") or frame.get("message") or "Gateway refusal"
        )
        if not isinstance(reason, str):
            raise UnexpectedResponseError("Invalid gateway refusal")
        error: Exception
        if reason == "outcome_unknown":
            error = TransportError("Gateway outcome unknown. Reconcile before retrying.")
        else:
            error = RequestRejectedError(reason, status=200, code=reason)
        if not self._ack.done():
            if frame.get("retryable") is True:
                self.lost(error)
            else:
                self._terminate(error)
            return
        if "request_id" in frame:
            request_id = frame["request_id"]
            if type(request_id) is not int or request_id < 0:
                raise UnexpectedResponseError("Invalid gateway refusal ID")
            self._interrupted.pop(request_id, None)
            matches = [self._requests[request_id]] if request_id in self._requests else []
        elif "client_order_id" in frame:
            client_id = frame["client_order_id"]
            if not isinstance(client_id, str):
                raise UnexpectedResponseError("Invalid gateway client order ID")
            matches = [item for item in self._requests.values() if item[1] == client_id]
            late = [key for key, value in self._interrupted.items() if value == client_id]
            if late:
                if not matches and len(late) == 1:
                    del self._interrupted[late[0]]
                    return
                error = TransportError("Ambiguous gateway refusal. Reconcile before retrying.")
        else:
            matches = list(self._requests.values())
            if not matches:
                self.lost(TransportError("Uncorrelated gateway refusal"))
                return
            if self._interrupted:
                # The refusal could belong to an interrupted request.
                error = TransportError("Uncorrelated gateway refusal. Reconcile before retrying.")
        if len(matches) > 1:
            self.lost(TransportError("Ambiguous gateway refusal. Reconcile before retrying."))
        elif matches and not matches[0][0].done():
            matches[0][0].set_exception(error)

    async def request(self, command: dict[str, Any]) -> dict[str, Any]:
        self._request_id += 1
        return await self._exchange(self._request_id, {**command, "request_id": self._request_id})

    async def control(self, command: dict[str, Any]) -> dict[str, Any]:
        # These acknowledgements have no request ID. Allow exactly one in flight.
        generation = self._generation
        async with self._control:
            if generation != self._generation:
                raise TransportError("Gateway connection changed before submission")
            return await self._exchange(0, command)

    async def _exchange(self, request_id: int, command: dict[str, Any]) -> dict[str, Any]:
        if not self.ready or self.closed:
            raise TransportError("Market-maker gateway is unavailable")
        if now_ms() >= self.key.expiry:
            raise UserInputError("Perps credentials have expired")
        pending = self.future()
        self._requests[request_id] = (
            pending,
            command.get("client_order_id") or command.get("coid"),
        )
        try:
            async with asyncio.timeout(10):
                await self.send(command)
                return await asyncio.shield(pending)
        except (TimeoutError, asyncio.CancelledError) as exc:
            error = TransportError("Gateway receipt interrupted. Reconcile before retrying.")
            if not pending.done():
                if request_id:
                    # Keep other quotes live while waiting for a late receipt.
                    self._interrupted[request_id] = self._requests[request_id][1]
                else:
                    # An untagged control receipt could satisfy the next control.
                    self.lost(error)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise error from exc
        finally:
            self._requests.pop(request_id, None)
            if not pending.done():
                pending.cancel()

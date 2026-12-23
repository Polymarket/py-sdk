# pyright: reportPrivateUsage=false
"""Provisioned gateway interoperability and trading over two local sockets."""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

import pytest
import respx
from eth_account import Account
from perps_retail_fixture import DOMAIN, AccountServer, account_server
from respx.models import Call
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from polymarket import (
    ApiKeyCreds,
    AsyncSecureClient,
    PerpsLeverageUpdate,
    PerpsOrderRequest,
    PerpsOrderTarget,
    PerpsPartialProtectionError,
    PerpsPositionTpSlTrigger,
    PerpsPositionTrailingStop,
    PerpsProtectionUnknownError,
    PerpsTpSlTrigger,
    RequestRejectedError,
    TransportError,
    UnexpectedResponseError,
    UserInputError,
)
from polymarket._internal.actions.perps.credentials import RetailCredential
from polymarket._internal.ws import connection
from polymarket.perps import perps_environment

_GATEWAY_KEY = "ee45ecb9aca01a0abd83ef56dd985c8c874e6e7f4aebcedf20bd8d88c2a0add7"
_REST = "https://perps.example"
_ORDERS = "wss://orders.example/ws-mm"
_ACCOUNT = "wss://account.example/v1/ws"
_MAX_ID = 2**64 - 1


def test_gateway_hello_matches_published_vector() -> None:
    # Public interoperability vector from v2/mm-sdk/tests/fixtures/ws-hello.json.
    owner = Account.from_key((1).to_bytes(32, "big"))
    domain = {**DOMAIN, "chainId": 1, "salt": "0x" + "0" * 63 + "7"}
    saved = {
        "account_id": 42,
        "private_key": "0x" + "07" * 32,
        "expires_at": datetime.fromtimestamp(1900000060, tz=UTC),
        "nonce": "17",
        "scope": 3,
        "wallet_signature": (
            "0xfd0c2c2b42749d14e19c5df9027c405209cf2a38e9b0178ee939d6b01f3fb9f2"
            "296c88ffdaea8d8f28847e1f0df4480cb366a7a7c77bc871e16796ddaa10f8af01"
        ),
        "market_maker_grant": {
            "gateway_public_key": "0x" + _GATEWAY_KEY,
            "nonce": "19",
            "wallet_signature": (
                "0xc935d45b0809da9a3e0bf2995495eef82cd839fd9e5700e6be0dc2861a355f27"
                "138ea085b0fb764fe4f5bc1888ab6014346546c9a9c66487d44afdbbfd4114b900"
            ),
        },
    }
    key = RetailCredential(saved, domain, owner.address)
    hello = key.market_maker_hello("01" * 32, ["ab" * 32, _GATEWAY_KEY], False, None)
    assert hello["signature"] == (
        "b642838874c2e13742e16e4fc65921460f82b769713c85f5fa04f73af83005e6"
        "596f9327c8c86e55829a2f7219a4af89a40ada80ab43119539608d2c1c60c209"
    )
    assert hello["delegation"]["nonce"] == 19
    assert hello["caller_delegation"]["nonce"] == 17
    assert hello["delegation"]["session_public_key"] == _GATEWAY_KEY
    assert hello["delegation"]["scope"] == (1 << 30) | 3
    with pytest.raises(UserInputError, match="does not match"):
        key.market_maker_hello("01" * 32, ["ab" * 32], False, owner)
    tampered = key.credentials.model_dump(mode="json")
    tampered["market_maker_grant"]["nonce"] = "20"
    with pytest.raises(UserInputError, match="do not match"):
        RetailCredential(tampered, domain, owner.address)


class _Gateway:
    def __init__(self, account: AccountServer) -> None:
        self.account = account
        self.hellos: list[dict[str, Any]] = []
        self.connections: asyncio.Queue[ServerConnection] = asyncio.Queue()
        self.socket: ServerConnection
        self.keys = [_GATEWAY_KEY]
        self.leases: respx.Route

    async def serve(self, ws: ServerConnection) -> None:
        self.socket = ws
        await self.send(
            type="hello_challenge",
            version=1,
            challenge=f"{len(self.hellos) + 1:064x}",
            gateway_public_keys=self.keys,
        )
        try:
            raw = await ws.recv()
        except ConnectionClosed:
            return
        hello = json.loads(raw)
        self.hellos.append(hello)
        await self.send(type="session_epoch_changed", version=1, lossy=False, resyncRequired=False)
        await self.send(type="hello_ack", version=1, account_id=7, features=hello["features"])
        self.connections.put_nowait(ws)
        await ws.wait_closed()

    async def send(self, **frame: Any) -> None:
        await self.socket.send(json.dumps(frame))

    async def receive(self) -> dict[str, Any]:
        return json.loads(await self.socket.recv())

    async def batch(self, *results: dict[str, Any]) -> dict[str, Any]:
        command = await self.receive()
        await self.send(type="batch_result", request_id=command["request_id"], results=results)
        return command


@asynccontextmanager
async def _client(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[AsyncSecureClient, _Gateway], None]:
    owner = Account.create()
    environment = perps_environment(
        rest_url=_REST,
        account_ws_url=_ACCOUNT,
        order_ws_url=_ORDERS,
        provisioned=True,
    )
    async with account_server() as account, respx.mock(assert_all_called=False) as api:
        gateway = _Gateway(account)
        gateway.leases = api.patch(_REST + "/v2/account/lease").respond(
            json={"ok": True, "wal_sequence": "3"}
        )
        api.get(_REST + "/v1/account/parents").respond(
            json=[{"parent_id": "17", "market": 7, "side": "buy"}]
        )
        api.get(_REST + "/v1/info/auth").respond(json={**DOMAIN, "chainId": "137"})
        api.get(_REST + "/v1/accounts/resolve").respond(
            json={"address": owner.address, "account_id": 7}
        )
        api.get(_REST + "/v1/info/instruments").respond(
            json=[{"instrument_id": 7, "price_decimals": 2, "quantity_decimals": 4}]
        )
        async with serve(gateway.serve, "127.0.0.1", 0) as server:
            gateway_url = f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}"

            async def local_socket(url: str, **kwargs: Any) -> Any:
                return await connect({_ORDERS: gateway_url, _ACCOUNT: account.url}[url], **kwargs)

            monkeypatch.setattr(connection, "ws_connect", local_socket)
            async with await AsyncSecureClient._create(
                private_key=owner.key.hex(),
                wallet=owner.address,
                environment=environment,
                credentials=ApiKeyCreds(key="test-key", passphrase="test", secret="dGVzdA=="),
                validate_credentials=False,
            ) as client:
                yield client, gateway


def test_credential_reuse_reconnect_and_epoch_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with _client(monkeypatch) as (client, gateway):
            async with await client.open_perps_session(cancel_on_disconnect=True) as session:
                first = await gateway.connections.get()
                saved = json.loads(session.credentials.model_dump_json())
                grant = saved["market_maker_grant"]
                assert grant["gateway_public_key"] == "0x" + _GATEWAY_KEY
                assert grant["wallet_signature"] not in repr(session.credentials)
                assert grant["wallet_signature"] not in session.credentials._repr_html_()
                assert isinstance(grant["nonce"], str)
                await first.close()
                event = await anext(session)
                assert event.type == "resync" and event.reason == "reconnect"
                await gateway.connections.get()
                assert gateway.account.generation == 1
                assert session.credentials.model_dump(mode="json") == saved
            async with await client.open_perps_session(
                credentials=saved, cancel_on_disconnect=True
            ) as second:
                assert second.credentials.model_dump(mode="json") == saved
                assert len({hello["signature"] for hello in gateway.hellos}) == 3
                for hello in gateway.hellos:
                    assert hello["features"] == {"cancel_on_disconnect": True}
                    assert hello["delegation"]["nonce"] == int(grant["nonce"])
                    assert hello["caller_delegation"]["nonce"] == int(saved["nonce"])
                    assert hello["delegation"]["wallet_signature"] == grant["wallet_signature"][2:]
                await gateway.send(
                    type="session_epoch_changed", version=1, lossy=True, resyncRequired=False
                )
                with pytest.raises(TransportError, match="reconciliation"):
                    await anext(second)
                assert second.closed
                with pytest.raises(TransportError):
                    await second.cancel_all_orders()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_cancelling_a_tagged_request_leaves_other_quotes_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with (
            _client(monkeypatch) as (client, gateway),
            await client.open_perps_session(cancel_on_disconnect=True) as session,
        ):
            abandoned = asyncio.create_task(session.cancel_order(instrument_id=7, order_id=1))
            first = await gateway.receive()
            other = asyncio.create_task(session.cancel_order(instrument_id=7, order_id=2))
            second = await gateway.receive()
            abandoned.cancel()
            with pytest.raises(asyncio.CancelledError):
                await abandoned
            await gateway.send(
                type="batch_result",
                request_id=second["request_id"],
                results=[{"index": 0, "terminal": {"status": "accepted", "order_id": "2"}}],
            )
            result = await other
            assert result.status == "ok" and result.order_id == 2

            # An untagged refusal is no longer safe to attribute to the sole waiter.
            next_order = asyncio.create_task(session.cancel_order(instrument_id=7, order_id=3))
            await gateway.receive()
            await gateway.send(type="error", code="rejected")
            with pytest.raises(TransportError, match="Reconcile"):
                await next_order
            await gateway.send(type="error", request_id=first["request_id"], code="late")
            current = asyncio.create_task(session.cancel_order(instrument_id=7, order_id=4))
            await gateway.receive()
            await gateway.send(type="error", code="rate_limit")
            with pytest.raises(RequestRejectedError, match="rate_limit"):
                await current
            assert len(gateway.hellos) == 1

            await gateway.send(type="error", code="unauthorized")
            event = await anext(session)
            assert event.type == "resync" and event.reason == "reconnect"

    asyncio.run(asyncio.wait_for(run(), 5))


def test_mixed_batches_retry_only_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    unknown = {"index": 1, "error": "outcome_unknown"}
    refused = {"index": 2, "error": "not_sent"}
    accepted = {"index": 0, "terminal": {"status": "accepted", "order_id": str(_MAX_ID)}}
    coid = "ab" * 16

    def order(client_id: str | None = None) -> PerpsOrderRequest:
        return PerpsOrderRequest(
            instrument_id=7,
            side="BUY",
            time_in_force="gtc",
            quantity="1.0001",
            price="123.45",
            post_only=True,
            client_order_id=client_id,
        )

    async def run() -> None:
        async with (
            _client(monkeypatch) as (client, gateway),
            await client.open_perps_session() as session,
        ):
            assert gateway.hellos[0]["features"] == {"cancel_on_disconnect": False}
            placements = asyncio.create_task(session.post_orders([order(), order(coid), order()]))
            command = await gateway.batch(refused, accepted, unknown)
            assert command["type"] == "batch_place"
            assert command["items"][0] == {
                "price_ticks": "12345",
                "quantity_lots": "10001",
                "market_id": 7,
                "side": "buy",
                "flags": 9,
                "tif": "gtc",
            }
            posted = await placements
            assert [item.status for item in posted] == ["ok", "unknown", "err"]
            assert posted[0].order_id == _MAX_ID and posted[1].client_order_id == coid
            assert posted[2].error == "not_sent"
            cancels = asyncio.create_task(
                session.cancel_orders(orders=[PerpsOrderTarget(7, i) for i in (_MAX_ID, 2, 3, 4)])
            )
            first = await gateway.batch(
                unknown,
                accepted,
                {"index": 3, "error": "not_sent"},
                {
                    "index": 2,
                    "terminal": {"status": "session_rejected", "reject_label": "order_in_flight"},
                },
            )
            assert first["type"] == "batch_cancel"
            retry = await gateway.batch(
                {"index": 0, "terminal": {"status": "accepted", "order_id": "3"}}
            )
            assert retry["items"] == [{"market_id": 7, "order_id": "3"}]
            cancelled = await cancels
            assert [item.status for item in cancelled] == ["ok", "unknown", "ok", "err"]
            assert [item.order_id for item in cancelled] == [_MAX_ID, 2, 3, 4]
            updates = [
                PerpsLeverageUpdate(instrument_id=i, leverage=2, cross_margin=False)
                for i in (7, 8, 9)
            ]
            leverages = asyncio.create_task(session.update_leverages(updates))
            sent = await gateway.batch(refused, unknown, {"index": 0, "status": "accepted"})
            assert sent["type"] == "updateLeverages"
            results = await leverages
            assert [item.status for item in results] == ["ok", "unknown", "err"]
            assert [item.instrument_id for item in results] == [7, 8, 9]
            leverage = asyncio.create_task(
                session.update_leverage(instrument_id=7, leverage=2, cross_margin=False)
            )
            await gateway.batch({"index": 0, "error": "outcome_unknown"})
            with pytest.raises(TransportError, match="unknown"):
                await leverage
            cancel = asyncio.create_task(
                session.cancel_order(instrument_id=7, client_order_id=coid)
            )
            await gateway.batch({"index": 0, "error": "outcome_unknown"})
            result = await cancel
            assert result.status == "unknown" and result.client_order_id == coid
            broken = asyncio.create_task(session.post_orders([order(), order()]))
            await gateway.batch(accepted, accepted)
            with pytest.raises(UnexpectedResponseError, match="indexes"):
                await broken

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("cancel_waiter", [False, True])
def test_gateway_placement_uses_shared_account_iterator(
    monkeypatch: pytest.MonkeyPatch, cancel_waiter: bool
) -> None:
    async def run() -> None:
        async with (
            _client(monkeypatch) as (client, gateway),
            await client.open_perps_session() as session,
        ):
            placed = asyncio.create_task(
                session.place_order(
                    instrument_id=7,
                    side="BUY",
                    quantity="1",
                    price="100",
                    time_in_force="gtc",
                    stop_loss=PerpsTpSlTrigger(trigger_price="95"),
                )
            )
            command = await gateway.receive()
            assert command["type"] == "place" and command["flags"] == 8
            assert command["legs"] == [
                {"kind": "stop_loss", "trigger_price_ticks": "9500", "quantity_lots": "10000"}
            ]
            coid = command["client_order_id"]
            if cancel_waiter:
                placed.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await placed
            await gateway.account.changes(
                {
                    "family": "order",
                    "facts": {
                        "oid": str(_MAX_ID),
                        "iid": 7,
                        "coid": coid,
                        "buy": True,
                        "p": "100",
                        "qty": "1",
                        "tif": "gtc",
                        "po": False,
                        "ro": False,
                        "status": "open",
                        "rest": "1",
                        "fill": "0",
                        "cts": 1751500000000,
                        "uts": 1751500000001,
                    },
                }
            )
            await gateway.send(
                type="order_placed",
                request_id=command["request_id"],
                client_order_id=coid,
                market_id=7,
                wal_sequence="1",
                order_id=str(_MAX_ID),
                leg_ids=["77"],
            )
            if cancel_waiter:
                event = await anext(session)
                assert event.type == "order" and event.payload.id == _MAX_ID
                assert event.payload.client_order_id == coid
                return
            result = await placed
            assert result.order.id == _MAX_ID
            assert result.tp_sl and result.tp_sl.stop_loss and result.tp_sl.stop_loss.order_id == 77
            event = await anext(session)
            assert event.type == "order" and event.payload == result.order
            rejected = asyncio.create_task(
                session.place_order(
                    instrument_id=7,
                    side="BUY",
                    quantity="1",
                    price="101",
                    time_in_force="gtc",
                    post_only=True,
                )
            )
            request = await gateway.receive()
            await gateway.send(
                type="order_rejected",
                client_order_id=request["client_order_id"],
                code="post_only_cross",
            )
            with pytest.raises(RequestRejectedError, match="post_only_cross"):
                await rejected
            missing_id = asyncio.create_task(
                session.place_order(
                    instrument_id=7, side="BUY", quantity="1", price="99", time_in_force="gtc"
                )
            )
            request = await gateway.receive()
            await gateway.send(
                type="order_placed",
                request_id=request["request_id"],
                client_order_id=request["client_order_id"],
                market_id=7,
                wal_sequence="2",
            )
            with pytest.raises(UnexpectedResponseError):
                await missing_id

    asyncio.run(asyncio.wait_for(run(), 10))


def test_controls_and_relative_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with (
            _client(monkeypatch) as (client, gateway),
            await client.open_perps_session() as session,
        ):
            for value in (999, 60001, True):
                with pytest.raises(UserInputError):
                    await session.arm_auto_cancel(ttl_ms=value)
            for _ in range(2):
                await session.arm_auto_cancel(ttl_ms=5000)
            assert len(gateway.leases.calls) == 2
            for call in cast(list[Call], gateway.leases.calls):
                assert json.loads(call.request.content) == {
                    "mode": "relative",
                    "ttl_ns": "5000000000",
                }
                assert call.request.headers["Authorization"].startswith("Matchbox-Session 7:")
            twap = asyncio.create_task(
                session.create_twap(
                    instrument_id=7,
                    side="BUY",
                    quantity="1.0001",
                    duration_ms=300000,
                    expires_at=1900000000000,
                )
            )
            command = await gateway.receive()
            assert command["type"] == "place_twap"
            assert command["total_lots"] == "10001" and command["duration_ns"] == "300000000000"
            assert command["command_deadline_ns"] == "1900000000000000000" and "exp" not in command
            await gateway.send(
                type="parent_accepted",
                operation="place_twap",
                market_id=7,
                parent_id="17",
                wal_sequence="4",
                ts=1900000000000,
            )
            assert (await twap).twap_id == 17
            chase = asyncio.create_task(
                session.create_chase(instrument_id=7, side="BUY", quantity="1", limit_price="100")
            )
            command = await gateway.receive()
            assert (
                command["type"] == "place_chase" and command["iid"] == 7 and command["lim"] == "100"
            )
            await gateway.send(
                type="parent_accepted",
                operation="place_chase",
                market_id=7,
                parent_id="17",
                wal_sequence="5",
            )
            assert (await chase).timestamp is None
            for task, operation in (
                (session.pause_twap(twap_id=17), "place_twap"),
                (session.resume_twap(twap_id=17), "place_twap"),
                (session.cancel_twap(twap_id=17), "cancel_parent"),
                (session.cancel_chase(chase_id=17), "cancel_parent"),
            ):
                control = asyncio.create_task(task)
                command = await gateway.receive()
                assert command["type"] == operation and command["market_id"] == 7
                await gateway.send(
                    type="parent_accepted",
                    operation=operation,
                    market_id=7,
                    parent_id="17",
                    wal_sequence="6",
                )
                await control
            cancel = asyncio.create_task(session.cancel_all_orders(instrument_id=7))
            assert (await gateway.receive()) == {"type": "cancel_all", "market_id": 7}
            margin = asyncio.create_task(session.update_margin(instrument_id=7, amount="2"))
            await gateway.send(type="cancel_all_accepted", market_id=7, wal_sequence="7")
            await cancel
            command = await gateway.receive()
            assert command["type"] == "update_margin" and command["amt"] == "2"
            await gateway.send(type="update_margin_accepted", wal_sequence="8")
            await margin

    asyncio.run(asyncio.wait_for(run(), 10))


def test_position_protection_keeps_confirmed_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from polymarket._internal.actions.perps import trading

    monkeypatch.setattr(trading, "_position_exit_buy", AsyncMock(return_value=False))

    async def run() -> None:
        async with (
            _client(monkeypatch) as (client, gateway),
            await client.open_perps_session() as session,
        ):
            for reason, expected in (
                ("outcome_unknown", PerpsProtectionUnknownError),
                ("not_sent", PerpsPartialProtectionError),
            ):
                protection = asyncio.create_task(
                    session.place_position_tp_sl(
                        instrument_id=7,
                        take_profit=PerpsPositionTpSlTrigger(trigger_price="110"),
                        stop_loss=PerpsPositionTrailingStop(
                            trailing_bps=50, activation_price="100"
                        ),
                    )
                )
                command = await gateway.batch(
                    {"index": 1, "error": reason},
                    {"index": 0, "terminal": {"status": "accepted", "order_id": "3"}},
                )
                assert (
                    command["items"][1]["trail_bps"] == 50 and command["items"][1]["act"] == "10000"
                )
                with pytest.raises(expected) as exc:
                    await protection
                assert exc.value.results[0].order_id == 3

    asyncio.run(asyncio.wait_for(run(), 10))


def test_disconnect_does_not_replay_or_sign_for_a_rotated_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with (
            _client(monkeypatch) as (client, gateway),
            await client.open_perps_session() as session,
        ):
            gateway.keys = ["fa" * 32]
            sent = asyncio.create_task(session.cancel_order(instrument_id=7, order_id=5))
            assert (await gateway.receive())["type"] == "batch_cancel"
            await gateway.socket.close()
            with pytest.raises(TransportError):
                await sent
            with pytest.raises(UserInputError, match="does not match"):
                await anext(session)
            assert session.closed and len(gateway.hellos) == 1

    asyncio.run(asyncio.wait_for(run(), 10))


def test_retail_rejects_gateway_only_controls_before_signing() -> None:
    async def run() -> None:
        owner = Account.create()
        environment = perps_environment(
            rest_url=_REST, account_ws_url=_ACCOUNT, order_ws_url=_ORDERS
        )
        async with await AsyncSecureClient._create(
            private_key=owner.key.hex(),
            wallet=owner.address,
            environment=environment,
            credentials=ApiKeyCreds(key="test-key", passphrase="test", secret="dGVzdA=="),
            validate_credentials=False,
        ) as client:
            with pytest.raises(UserInputError, match="provisioned"):
                await client.open_perps_session(cancel_on_disconnect=True)

    with pytest.raises(UserInputError, match="secure"):
        perps_environment(
            rest_url=_REST,
            account_ws_url=_ACCOUNT,
            order_ws_url="ws://orders.example",
            provisioned=True,
        )
    asyncio.run(run())

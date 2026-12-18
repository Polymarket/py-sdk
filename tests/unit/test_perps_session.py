# pyright: reportPrivateUsage=false
"""Perps session behavior against a local WebSocket server."""

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from perps_retail_fixture import account_server, vector_key
from websockets.asyncio.server import ServerConnection, serve

from polymarket._internal.perps_session import PerpsSession
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import (
    AutoCancelDailyLimitError,
    RequestRejectedError,
    TransportError,
    UnexpectedResponseError,
    UserInputError,
)
from polymarket.errors import TimeoutError as SDKTimeoutError
from polymarket.models.perps.orders import PerpsLeverageUpdateRejection
from polymarket.models.perps.requests import PerpsLeverageUpdate

Handler = Callable[[ServerConnection], Awaitable[None]]


async def _handshake(ws: ServerConnection) -> None:
    msg = json.loads(await ws.recv())
    assert msg["op"] == {"type": "auth"}
    assert msg["authorization"].startswith("Matchbox-Session 7:")
    await ws.send(json.dumps({"id": msg["id"], "data": [{"status": "ok"}]}))


@asynccontextmanager
async def _open_session(url: str) -> AsyncGenerator[PerpsSession, None]:
    async with (
        account_server() as account,
        PerpsSession(
            chain_id=137,
            credential=vector_key(),
            rest_url="https://perps.test",
            account_ws_url=account.url,
            order_ws_url=url,
        ) as session,
    ):
        await session.open()
        yield session


@asynccontextmanager
async def ws_server(handler: Handler) -> AsyncGenerator[str, None]:
    server = await serve(handler, host="127.0.0.1", port=0)
    try:
        port = next(iter(server.sockets)).getsockname()[1]
        yield f"ws://127.0.0.1:{port}"
    finally:
        server.close()
        await server.wait_closed()


def _is_ping(message: dict[str, Any]) -> bool:
    return message.get("id") == 0


def _order_update(
    order_id: int,
    *,
    client_order_id: str | None = None,
    sequence: int = 1,
    reduce_only: bool | None = None,
) -> dict[str, Any]:
    update: dict[str, Any] = {
        "ch": "orders",
        "ts": 1751500000000,
        "ets": 1751499999000,
        "sq": sequence,
        "data": {
            "oid": order_id,
            "iid": 1,
            "buy": True,
            "p": "0.5",
            "qty": "10",
            "tif": "gtc",
            "po": False,
            "ro": reduce_only or False,
            "status": "open",
            "rest": "10",
            "fill": "0",
            "cts": 1751500000000,
            "uts": 1751500000001,
        },
    }
    if client_order_id is not None:
        update["data"]["coid"] = client_order_id
    return update


def test_gtd_batch_revalidates_expiry_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    from polymarket.models.perps.requests import PerpsOrderRequest

    commands: list[dict[str, Any]] = []
    expiry = 1_893_456_000_123
    monkeypatch.setattr(
        "polymarket.models.perps.requests.time.time_ns", lambda: (expiry - 1) * 1_000_000
    )
    valid = PerpsOrderRequest(
        instrument_id=1, side="BUY", price="1", quantity="1", time_in_force="gtc"
    )
    delayed = PerpsOrderRequest(
        instrument_id=1, side="BUY", price="1", quantity="1", time_in_force="gtd", gtd_expiry=expiry
    )
    monkeypatch.setattr("polymarket.models.perps.requests.time.time_ns", lambda: expiry * 1_000_000)

    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            commands.append(message)
            await ws.send(json.dumps({"id": message["id"], "data": [{"status": "ok", "oid": 1}]}))

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            with pytest.raises(UserInputError, match="strictly in the future"):
                await session.post_orders([valid, delayed])
            await session.post_orders([valid])
            assert len(commands) == 1
            assert len(commands[0]["op"]["args"]) == 1

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_place_order_update_timeout_cleans_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polymarket._internal.actions.perps import trading

    monkeypatch.setattr(trading, "_ORDER_PLACEMENT_UPDATE_TIMEOUT_S", 0.01)

    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            await ws.send(json.dumps({"id": message["id"], "data": [{"status": "ok", "oid": 77}]}))

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            with pytest.raises(SDKTimeoutError, match="confirmation timed out"):
                await session.place_order(
                    instrument_id=1,
                    side="BUY",
                    price="0.5",
                    quantity="10",
                    time_in_force="gtc",
                )
            assert session._event_waiters == []

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_place_order_rejection_raises_request_rejected() -> None:
    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            await ws.send(
                json.dumps(
                    {
                        "id": message["id"],
                        "data": [{"status": "err", "error": "insufficient margin"}],
                    }
                )
            )

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            with pytest.raises(RequestRejectedError, match="insufficient margin"):
                await session.place_order(
                    instrument_id=1,
                    side="BUY",
                    price="0.5",
                    quantity="10",
                    time_in_force="gtc",
                )
            assert session._event_waiters == []

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_post_orders_preserves_low_level_client_ids_and_error_acks() -> None:
    from polymarket.models.perps.requests import PerpsOrderRequest

    commands: list[dict[str, Any]] = []
    supplied_client_order_id = "aabbccddeeff00112233445566778899"

    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            commands.append(message)
            await ws.send(
                json.dumps(
                    {
                        "id": message["id"],
                        "data": [
                            {"status": "ok", "oid": 77},
                            {"status": "err", "error": "insufficient margin"},
                        ],
                    }
                )
            )

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            acks = await session.post_orders(
                [
                    PerpsOrderRequest(
                        instrument_id=1,
                        side="BUY",
                        price="0.5",
                        quantity="10",
                        time_in_force="gtc",
                    ),
                    PerpsOrderRequest(
                        instrument_id=1,
                        side="SELL",
                        price="0.6",
                        quantity="5",
                        time_in_force="gtc",
                        client_order_id=supplied_client_order_id,
                    ),
                ]
            )
            assert [ack.status for ack in acks] == ["ok", "err"]
            assert acks[1].error == "insufficient margin"

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))
    args = commands[0]["op"]["args"]
    assert "c" not in args[0]
    assert args[1]["c"] == supplied_client_order_id


def test_arm_auto_cancel_rejects_deadline_less_than_five_seconds_ahead() -> None:
    async def run() -> None:
        session = PerpsSession(
            chain_id=137,
            credential=vector_key(),
            rest_url="http://127.0.0.1:9",
            account_ws_url="ws://127.0.0.1:9",
            order_ws_url="ws://127.0.0.1:9",
        )
        try:
            with pytest.raises(UserInputError, match="at least 5 seconds"):
                await session.arm_auto_cancel(
                    cancel_at=datetime.now(tz=UTC) + timedelta(milliseconds=4_999)
                )
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_arm_auto_cancel_daily_limit_raises_typed_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"status": "err", "error": "auto_cancel_daily_limit_reached"},
            request=request,
        )

    async def run() -> None:
        session = PerpsSession(
            chain_id=137,
            credential=vector_key(),
            rest_url="https://perps.test",
            account_ws_url="ws://127.0.0.1:9",
            order_ws_url="ws://127.0.0.1:9",
        )
        session._api = AsyncTransport(
            base_url="https://perps.test",
            client=httpx.AsyncClient(
                base_url="https://perps.test",
                transport=httpx.MockTransport(handler),
            ),
        )
        try:
            with pytest.raises(AutoCancelDailyLimitError) as excinfo:
                await session.arm_auto_cancel(cancel_at=datetime.now(tz=UTC) + timedelta(minutes=1))
            assert excinfo.value.status == 422
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_update_leverages_preserves_order_and_mixed_results() -> None:
    commands: list[dict[str, Any]] = []

    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            commands.append(message)
            await ws.send(
                json.dumps(
                    {
                        "id": message["id"],
                        "data": [
                            {
                                "status": "ok",
                                "instrument_id": 2,
                                "leverage": 10,
                                "cross": True,
                            },
                            {
                                "status": "err",
                                "instrument_id": 1,
                                "error": "internal_error",
                            },
                        ],
                    }
                )
            )

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            results = await session.update_leverages(
                [
                    PerpsLeverageUpdate(instrument_id=2, leverage=10, cross_margin=True),
                    PerpsLeverageUpdate(instrument_id=1, leverage=5, cross_margin=False),
                ]
            )
            assert [result.instrument_id for result in results] == [2, 1]
            assert [result.status for result in results] == ["ok", "err"]
            assert isinstance(results[1], PerpsLeverageUpdateRejection)
            assert results[1].error == "internal_error"

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))
    assert commands[0]["req"] == "post"
    assert commands[0]["op"] == {
        "type": "updateLeverages",
        "args": [
            {"cross": True, "iid": 2, "lev": 10},
            {"cross": False, "iid": 1, "lev": 5},
        ],
    }
    assert commands[0]["authorization"].startswith("Matchbox-Session 7:")


def test_update_leverages_request_rejection_raises() -> None:
    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            await ws.send(
                json.dumps(
                    {
                        "id": message["id"],
                        "data": [{"status": "err", "error": "batch_rate_limited"}],
                    }
                )
            )

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            with pytest.raises(RequestRejectedError, match="batch_rate_limited"):
                await session.update_leverages(
                    [PerpsLeverageUpdate(instrument_id=1, leverage=5, cross_margin=False)]
                )

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


@pytest.mark.parametrize(
    "response",
    [
        [],
        [{"status": "ok", "instrument_id": 1, "leverage": 5, "cross": False}],
        [
            {"status": "err", "instrument_id": 2, "error": "invalid_leverage"},
            {"status": "ok", "instrument_id": 1, "leverage": 5, "cross": False},
        ],
        *[
            [
                {"status": "ok", "instrument_id": 1, "leverage": 5, "cross": False, **fields},
                {"status": "ok", "instrument_id": 2, "leverage": 5, "cross": False},
            ]
            for fields in (
                {"instrument_id": True, "leverage": -5, "cross": "false"},
                {"instrument_id": True},
                {"instrument_id": "1"},
                {"leverage": True},
                {"leverage": "5"},
                {"leverage": 0},
                {"leverage": -5},
                {"leverage": 2**32},
                {"cross": "false"},
                {"cross": 0},
            )
        ],
        [
            {"status": "err", "instrument_id": True, "error": "invalid_leverage"},
            {"status": "ok", "instrument_id": 2, "leverage": 5, "cross": False},
        ],
    ],
)
def test_update_leverages_rejects_malformed_or_misordered_results(response: object) -> None:
    commands: list[dict[str, Any]] = []

    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            commands.append(message)
            await ws.send(json.dumps({"id": message["id"], "data": response}))

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            with pytest.raises(UnexpectedResponseError, match="unexpected response"):
                await session.update_leverages(
                    [
                        PerpsLeverageUpdate(instrument_id=1, leverage=5, cross_margin=False),
                        PerpsLeverageUpdate(instrument_id=2, leverage=5, cross_margin=False),
                    ]
                )

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))
    assert len(commands) == 1


def test_update_leverages_connection_loss_does_not_resubmit() -> None:
    commands: list[dict[str, Any]] = []

    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            commands.append(message)
            await ws.close()

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            with pytest.raises(TransportError, match="disconnected"):
                await session.update_leverages(
                    [
                        PerpsLeverageUpdate(instrument_id=1, leverage=5, cross_margin=False),
                    ]
                )

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))
    assert len(commands) == 1


def test_update_leverages_validates_batch_before_transport() -> None:
    async def run() -> None:
        session = PerpsSession(
            chain_id=137,
            credential=vector_key(),
            rest_url="http://127.0.0.1:9",
            account_ws_url="ws://127.0.0.1:9",
            order_ws_url="ws://127.0.0.1:9",
        )
        try:
            with pytest.raises(UserInputError, match="between 1 and 100"):
                await session.update_leverages([])
            update = PerpsLeverageUpdate(instrument_id=1, leverage=5, cross_margin=False)
            with pytest.raises(UserInputError, match="duplicate 1"):
                await session.update_leverages([update, update])
            with pytest.raises(UserInputError, match="between 1 and 100"):
                await session.update_leverages(
                    [
                        PerpsLeverageUpdate(instrument_id=index, leverage=1, cross_margin=False)
                        for index in range(101)
                    ]
                )
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_update_margin_sends_signed_command_and_completes() -> None:
    commands: list[dict[str, Any]] = []

    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            commands.append(message)
            await ws.send(json.dumps({"id": message["id"], "data": {"status": "ok"}}))

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            result = await session.update_margin(
                instrument_id=3, amount=Decimal("100.000000000000000001")
            )
            assert result is None

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))
    assert commands[0]["op"] == {
        "type": "updateMargin",
        "args": {"amt": "100.000000000000000001", "iid": 3},
    }
    assert commands[0]["req"] == "post"
    assert commands[0]["authorization"].startswith("Matchbox-Session 7:")


def test_update_leverage_rejection_surfaces_server_error() -> None:
    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            await ws.send(
                json.dumps(
                    {"id": message["id"], "data": {"status": "err", "error": "invalid_leverage"}}
                )
            )

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            with pytest.raises(RequestRejectedError, match="invalid_leverage"):
                await session.update_leverage(instrument_id=1, leverage=100, cross_margin=False)

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_update_margin_rejection_surfaces_request_rejected_error() -> None:
    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        async for raw in ws:
            message = json.loads(raw)
            if _is_ping(message):
                continue
            assert message["op"] == {
                "type": "updateMargin",
                "args": {"amt": "-25.00", "iid": 3},
            }
            await ws.send(
                json.dumps(
                    {
                        "id": message["id"],
                        "data": {"status": "err", "error": "margin_below_required_initial"},
                    }
                )
            )

    async def run() -> None:
        async with ws_server(handler) as url, _open_session(url) as session:
            with pytest.raises(RequestRejectedError, match="margin_below_required_initial"):
                await session.update_margin(instrument_id=3, amount="-25.00")

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_update_margin_validates_public_inputs_before_sending() -> None:
    async def run() -> None:
        session = PerpsSession(
            chain_id=137,
            credential=vector_key(),
            rest_url="http://127.0.0.1:9",
            account_ws_url="ws://127.0.0.1:9",
            order_ws_url="ws://127.0.0.1:9",
        )
        try:
            with pytest.raises(UserInputError, match="non-negative"):
                await session.update_margin(instrument_id=-1, amount="1")
            with pytest.raises(UserInputError, match="amount must be a valid decimal"):
                await session.update_margin(instrument_id=1, amount="not-a-decimal")
            with pytest.raises(UserInputError, match="amount must be finite"):
                await session.update_margin(instrument_id=1, amount="NaN")
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_commands_fail_fast_after_close() -> None:
    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        with contextlib.suppress(Exception):
            async for _ in ws:
                pass

    async def run() -> None:
        async with ws_server(handler) as url:
            async with _open_session(url) as session:
                pass
            with pytest.raises(TransportError, match="closed|unavailable"):
                await session.cancel_order(instrument_id=1, order_id=1)

    asyncio.run(asyncio.wait_for(run(), timeout=10.0))


def test_builder_consent_serializes_versions_and_commits_only_confirmed_terms() -> None:
    from eth_account import Account
    from eth_account.messages import encode_typed_data

    from polymarket._internal.actions.perps.signing import build_perps_op_typed_data
    from polymarket.models.perps import PerpsBuilderAttribution

    async def run() -> None:
        signer = Account.from_key("0x" + "23" * 32)
        builder = "0x" + "ab" * 20
        other_builder = "0x" + "cd" * 20
        started = asyncio.Event()
        release = asyncio.Event()
        grants: dict[str, dict[str, Any]] = {}
        posted: list[dict[str, Any]] = []
        requests: list[httpx.Request] = []
        reject = False
        cap = "0.0002"
        reject_status = False

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/v1/info/builder":
                if reject_status:
                    return httpx.Response(400, json={"error": "status unavailable"})
                return httpx.Response(
                    200,
                    json={
                        "address": request.url.params["address"],
                        "registered": True,
                        "enabled": True,
                        "admission_enabled": True,
                        "max_fee_rate": cap,
                    },
                )
            if request.method == "GET":
                saved = grants.get(str(request.url.params["builder"]).lower())
                return httpx.Response(200, json={"data": [saved] if saved else []})
            body = json.loads(request.content)
            args = body["op"]["args"]
            posted.append(args)
            typed = build_perps_op_typed_data(
                chain_id=137,
                op=[
                    "approveBuilder",
                    [args["builder"], args["max_fee_rate"], args["approval_version"]],
                ],
                salt=body["salt"],
                timestamp_ms=body["ts"],
            )
            assert (
                Account.recover_message(
                    encode_typed_data(full_message=typed), signature=body["sig"]
                )
                == signer.address
            )
            if len(posted) == 1:
                started.set()
                await release.wait()
            if reject:
                return httpx.Response(400, json={"error": "rejected"})
            approval = {**args, "trader": signer.address, "timestamp": 1751500000001, "sequence": 2}
            grants[args["builder"].lower()] = approval
            return httpx.Response(200, json=approval)

        session = PerpsSession(
            chain_id=137,
            credential=vector_key(),
            rest_url="https://perps.test",
            account_ws_url="ws://127.0.0.1:9",
            order_ws_url="ws://unused",
            owner_signer=signer,
            builder_attribution=builder,
        )
        await session._api.close()
        session._api = AsyncTransport(
            base_url="https://perps.test",
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(handler), base_url="https://perps.test"
            ),
        )
        try:
            pending = asyncio.create_task(session.approve_builder_fee(max_fee_rate="0.0002"))
            await started.wait()
            queued_revoke = asyncio.create_task(session.revoke_builder_fee())
            await asyncio.sleep(0)
            assert session.builder_attribution is None and len(posted) == 1
            release.set()
            await pending
            await queued_revoke
            assert [(p["builder"], p["approval_version"], p["max_fee_rate"]) for p in posted] == [
                (builder, 1, "0.0002"),
                (builder, 2, "0"),
            ]
            assert session.builder_attribution is None
            await session.approve_builder_fee(builder_address=builder, max_fee_rate="0.0003")
            terms = PerpsBuilderAttribution(address=builder, fee_rate=Decimal("0.0002"))
            assert session.builder_attribution == terms
            cap = "0.001"
            request_count = len(requests)
            with pytest.raises(TypeError, match="max_fee_rate"):
                await session.approve_builder_fee()  # type: ignore[call-arg]
            assert len(requests) == request_count
            await session.approve_builder_fee(builder_address=builder, max_fee_rate="0.0003")
            terms = PerpsBuilderAttribution(address=builder, fee_rate=Decimal("0.0003"))
            assert session.builder_attribution == terms
            reject_status = True
            with pytest.raises(RequestRejectedError):
                await session.approve_builder_fee(builder_address=builder, max_fee_rate="0.0001")
            assert session.builder_attribution == terms
            assert len(posted) == 5
            reject = True
            with pytest.raises(RequestRejectedError):
                await session.approve_builder_fee(
                    builder_address=other_builder, max_fee_rate="0.0004"
                )
            with pytest.raises(RequestRejectedError):
                await session.revoke_builder_fee()
            assert session.builder_attribution == terms
            reject = False
            await session.revoke_builder_fee(other_builder)
            assert session.builder_attribution == terms
            revoked = await session.approve_builder_fee(max_fee_rate="0")
            assert revoked.approval_version == 6 and session.builder_attribution is None
            reject_status = False
            cap = "0"
            await session.approve_builder_fee(builder_address=builder, max_fee_rate="0.0003")
            assert session.builder_attribution is None
            cap = "0.0002"
            await session.approve_builder_fee(max_fee_rate="0.0002")
            assert session.builder_attribution == PerpsBuilderAttribution(
                address=builder, fee_rate=Decimal("0.0002")
            )
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(run(), timeout=10))


@pytest.mark.parametrize(
    "state",
    ["approved", "lower_cap", "inactive", "missing", "revoked", "zero_cap"],
)
def test_builder_setup_restores_consent_without_writes(state: str) -> None:
    from eth_account import Account

    from polymarket.models.perps import PerpsOrderRequest

    async def run() -> None:
        builder = "0x" + "ab" * 20
        reads: list[str] = []
        cap = "0" if state == "zero_cap" else "0.0001" if state == "lower_cap" else "0.0003"
        disabled = state in ("missing", "revoked", "zero_cap")
        posted: list[dict[str, Any]] = []

        async def handler(ws: ServerConnection) -> None:
            await _handshake(ws)
            async for raw in ws:
                frame = json.loads(raw)
                if _is_ping(frame):
                    continue
                row = frame["op"]["args"][0]
                if disabled:
                    assert "builder" not in row
                else:
                    assert row["builder"] == {
                        "address": builder,
                        "fee_rate": str(min(Decimal(cap), Decimal("0.0002"))),
                    }
                await ws.send(
                    json.dumps({"id": frame["id"], "data": [{"status": "ok", "oid": 77}]})
                )

        def response(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                args = json.loads(request.content)["op"]["args"]
                posted.append(args)
                assert args["builder"] == builder
                return httpx.Response(
                    200,
                    json={
                        **args,
                        "trader": "0x" + "12" * 20,
                        "timestamp": 1751500000000,
                        "sequence": 2,
                    },
                )
            assert request.method == "GET"
            reads.append(request.url.path)
            if request.url.path == "/v1/info/builder":
                assert request.url.params["address"] == builder
                return httpx.Response(
                    200,
                    json={
                        "address": builder,
                        "registered": True,
                        "enabled": state != "inactive",
                        "admission_enabled": True,
                        "max_fee_rate": cap,
                    },
                )
            assert request.url.path == "/v1/account/builder-approvals"
            assert request.url.params["builder"] == builder
            assert request.headers["Authorization"].startswith("Matchbox-Session 7:")
            return httpx.Response(
                200,
                json={
                    "data": []
                    if state == "missing"
                    else [
                        {
                            "trader": "0x" + "12" * 20,
                            "builder": builder.upper().replace("0X", "0x"),
                            "max_fee_rate": "0" if state == "revoked" else "0.0002",
                            "approval_version": 1,
                            "timestamp": 1751500000000,
                            "sequence": 1,
                        }
                    ]
                },
            )

        async with ws_server(handler) as url, account_server() as account:
            session = PerpsSession(
                chain_id=137,
                credential=vector_key(),
                builder_attribution=builder,
                owner_signer=Account.from_key("0x" + "23" * 32),
                rest_url="https://perps.test",
                account_ws_url=account.url,
                order_ws_url=url,
            )
            await session._api.close()
            session._api = AsyncTransport(
                base_url="https://perps.test",
                client=httpx.AsyncClient(
                    transport=httpx.MockTransport(response),
                    base_url="https://perps.test",
                    event_hooks={"request": [vector_key().sign_request]},
                ),
            )
            try:
                if state != "inactive":
                    await session.open()
                    orders = [
                        PerpsOrderRequest(
                            instrument_id=1, side="BUY", quantity="1", time_in_force="ioc"
                        )
                    ]
                    await session.post_orders(orders)
                    assert reads == ["/v1/info/builder", "/v1/account/builder-approvals"]
                    assert not posted
                    if disabled:
                        cap = "0.0001"
                        await session.approve_builder_fee(max_fee_rate="0.0001")
                        disabled = False
                        await session.post_orders(orders)
                else:
                    with pytest.raises(UserInputError):
                        await session.open()
            finally:
                await session.close()

    asyncio.run(asyncio.wait_for(run(), timeout=10))


def test_trailing_take_profit_is_rejected_before_reads_or_commands() -> None:
    from typing import cast

    from polymarket import PerpsPositionTrailingStop

    async def run() -> None:
        session = PerpsSession(
            chain_id=137,
            credential=vector_key(),
            rest_url="https://perps.test",
            account_ws_url="ws://127.0.0.1:9",
            order_ws_url="ws://perps.test",
        )
        try:
            with pytest.raises(UserInputError, match="take_profit"):
                await session.place_position_tp_sl(
                    instrument_id=1,
                    take_profit=cast(Any, PerpsPositionTrailingStop(trailing_bps=200)),
                )
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("update_first", [True, False])
@pytest.mark.parametrize("attached", [True, False])
def test_retail_place_waits_for_matching_account_order(update_first: bool, attached: bool) -> None:
    from polymarket import PerpsTpSlTrigger

    async def run() -> None:
        async with account_server() as account:

            async def handler(ws: ServerConnection) -> None:
                await _handshake(ws)
                command = json.loads(await ws.recv())
                args = command["op"]["args"]
                assert command["op"]["type"] == "createOrders"
                parent = args[0]
                assert command["authorization"].startswith("Matchbox-Session 7:")
                oid = 2**64 - 11
                facts = _order_update(oid, client_order_id=parent["c"])["data"]
                # An earlier update sharing the client order ID cannot confirm another order.
                await account.changes({"family": "order", "facts": {**facts, "oid": 1}})
                ack = {
                    "id": command["id"],
                    "data": [
                        {
                            "status": "ok",
                            "oid": str(oid),
                            **({"leg_ids": [str(oid + 1)]} if attached else {}),
                        }
                    ],
                }
                if update_first:
                    await account.changes({"family": "order", "facts": facts}, seq=3)
                await ws.send(json.dumps(ack))
                if not update_first:
                    await account.changes({"family": "order", "facts": facts}, seq=3)
                cancel = json.loads(await ws.recv())
                assert cancel["op"] == {
                    "type": "cancelOrders",
                    "args": [{"iid": 1, "oid": str(oid)}],
                }
                await ws.send(
                    json.dumps({"id": cancel["id"], "data": [{"status": "ok", "oid": str(oid)}]})
                )
                await ws.wait_closed()

            async with (
                ws_server(handler) as url,
                PerpsSession(
                    chain_id=137,
                    credential=vector_key(),
                    rest_url="https://perps.test",
                    account_ws_url=account.url,
                    order_ws_url=url,
                ) as session,
            ):
                await session.open()
                placed = await session.place_order(
                    instrument_id=1,
                    side="BUY",
                    price="0.5",
                    quantity="10",
                    time_in_force="gtc",
                    stop_loss=PerpsTpSlTrigger(trigger_price="0.2") if attached else None,
                )
                assert placed.order.id == 2**64 - 11
                if attached:
                    assert (
                        placed.tp_sl
                        and placed.tp_sl.stop_loss
                        and placed.tp_sl.stop_loss.order_id == placed.order.id + 1
                    )
                result = await session.cancel_order(instrument_id=1, order_id=placed.order.id)
                assert result.status == "ok" and not session._event_waiters
                assert (await anext(session)).type == "order"

    asyncio.run(asyncio.wait_for(run(), 5))


def test_account_reconnect_preserves_iterator_and_order_socket() -> None:
    async def handler(ws: ServerConnection) -> None:
        await _handshake(ws)
        await ws.wait_closed()

    async def run() -> None:
        async with (
            account_server() as account,
            ws_server(handler) as url,
            PerpsSession(
                chain_id=137,
                credential=vector_key(),
                rest_url="https://perps.test",
                account_ws_url=account.url,
                order_ws_url=url,
            ) as session,
        ):
            await session.open()
            iterator = aiter(session)
            assert account.connection
            await account.connection.close()
            assert (await asyncio.wait_for(anext(iterator), 5)).type == "resync"
            async with asyncio.timeout(5):
                while account.generation < 2 or not session._feed.ready:
                    await asyncio.sleep(0.01)
            assert session._entry.ready
            await account.changes(
                {"family": "balance", "facts": {"symbol": "pUSD", "balance": "2", "value": "2"}}
            )
            assert (await anext(iterator)).type == "balance"

    asyncio.run(asyncio.wait_for(run(), 8))


def test_builder_position_protection_refused_before_transport() -> None:
    from polymarket import PerpsBuilderAttribution, PerpsPositionTpSlTrigger

    async def run() -> None:
        async with PerpsSession(
            chain_id=137,
            credential=vector_key(),
            rest_url="https://perps.test",
            account_ws_url="ws://localhost",
            order_ws_url="ws://localhost",
            builder_attribution=PerpsBuilderAttribution(
                address="0x" + "ab" * 20, fee_rate=Decimal("0.0001")
            ),
        ) as session:
            with pytest.raises(UserInputError, match="builder attribution"):
                await session.place_position_tp_sl(
                    instrument_id=1, stop_loss=PerpsPositionTpSlTrigger(trigger_price="10")
                )

    asyncio.run(run())

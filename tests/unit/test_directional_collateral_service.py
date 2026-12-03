# pyright: reportPrivateUsage=false
import asyncio
import dataclasses
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from _relayer_helpers import (
    install_combos_handler,
    install_relayer_routes,
    install_sync_combos_handler,
    install_sync_relayer_handler,
    make_deposit_client,
    make_proxy_client,
    make_safe_client,
    make_session_client,
    make_sync_deposit_client,
    request_json,
)
from eth_abi.abi import decode as abi_decode

from polymarket._internal.actions import combos
from polymarket._internal.environment import PRODUCTION_CONFIG, with_environment_config
from polymarket.environments import PRODUCTION
from polymarket.errors import RequestRejectedError, UnexpectedResponseError, UserInputError
from polymarket.models.collateral_return import (
    DirectionalCollateralReturnScope,
    DirectionalSplitPlanResponse,
)

EVENT = "0x0400112233445566778899aabbccddeeff000400000000000000000000"
PLAN = "0x" + "ab" * 32
CALLS = [
    {"to": PRODUCTION_CONFIG.protocol_v2_router, "data": "0x1234"},
    {"to": PRODUCTION_CONFIG.protocol_v2_router, "data": "0xabcd"},
]


def directional_payload(wallet: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "scope": "directional_split",
        "plan_hash": PLAN,
        "chain_id": 137,
        "wallet": wallet,
        "block_number": "17",
        "starting_pusd": "20",
        "net_pusd_out": "-2",
        "final_pusd": "18",
        "required_pusd_input": "2",
        "operations": [
            {
                "kind": "split_directional",
                "event_id": EVENT + "000000",
                "low_line": 1,
                "high_line": 3,
                "amount": "2000000",
                "pusd_out": "0",
                "pusd_in": "2000000",
            }
        ],
        "operation_count": 1,
        "truncated": False,
        "estimated_cost": 3,
        "required_positions": [],
        "candidate_position_ids": [],
        "router_calls": CALLS,
    }
    payload.update(overrides)
    return payload


def test_directional_plan_preserves_order_units_and_unknown_kinds() -> None:
    plan = DirectionalSplitPlanResponse.parse_response(directional_payload("0x" + "11" * 20))
    assert plan.scope is DirectionalCollateralReturnScope.DIRECTIONAL_SPLIT
    assert plan.net_pusd_out == Decimal("-2")
    assert [call.data for call in plan.router_calls] == ["0x1234", "0xabcd"]
    assert plan.operations[0].event_id == EVENT
    assert plan.operations[0].amount == Decimal("2")
    assert plan.operations[0].pusd_in == Decimal("2")
    unknown = DirectionalSplitPlanResponse.parse_response(
        directional_payload(
            "0x" + "11" * 20,
            operations=[
                {"kind": "future_directional", "event_id": EVENT, "amount": "1", "pusd_out": "0"}
            ],
        )
    )
    assert unknown.operations[0].kind == "future_directional"


def test_directional_plan_requires_ordered_calls_without_legacy_fallback() -> None:
    payload = directional_payload("0x" + "11" * 20)
    del payload["router_calls"]
    payload["router_call"] = CALLS[0]
    with pytest.raises(UnexpectedResponseError):
        DirectionalSplitPlanResponse.parse_response(payload)


def test_plan_split_formats_budget_and_protocol_event_without_rounding() -> None:
    captured: list[httpx.Request] = []

    async def run() -> None:
        client = await make_deposit_client()

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json=directional_payload(str(client.wallet)))

        install_combos_handler(client, handler)
        try:
            plan = await combos.plan_split(
                client._ctx, max_pusd_input=Decimal("2.000001"), event_id=EVENT
            )
            assert plan.scope is DirectionalCollateralReturnScope.DIRECTIONAL_SPLIT
        finally:
            await client.close()

    asyncio.run(run())
    assert request_json(captured[0]) == {
        "wallet": request_json(captured[0])["wallet"],
        "scope": "directional_split",
        "max_pusd_input": "2.000001",
        "event_id": EVENT + "000000",
    }


@pytest.mark.parametrize(
    "amount",
    [
        Decimal("0"),
        Decimal("-1"),
        Decimal("0.0000001"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal(2) ** 256,
    ],
)
def test_plan_split_rejects_bad_budget_before_network(amount: Decimal) -> None:
    async def run() -> None:
        client = await make_deposit_client()

        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("invalid budgets must not be sent")

        install_combos_handler(client, handler)
        try:
            with pytest.raises(UserInputError):
                await combos.plan_split(client._ctx, max_pusd_input=amount)
        finally:
            await client.close()

    asyncio.run(run())


def test_directional_execution_sends_exact_ordered_calls_and_scope() -> None:
    captured: list[httpx.Request] = []

    async def run() -> None:
        client = await make_deposit_client()
        install_relayer_routes(
            client,
            [],
            {
                "/v1/account/transactions/params": {
                    "address": client._ctx.signer.address,
                    "nonce": "3",
                }
            },
        )

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(
                200,
                json={"state": "STATE_NEW", "transactionHash": None, "transactionID": "dcr-plan"},
            )

        install_combos_handler(client, handler)
        try:
            plan = DirectionalSplitPlanResponse.parse_response(
                directional_payload(str(client.wallet))
            )
            handle = await combos.execute_split_plan(client._ctx, plan=plan)
            assert handle.transaction_id == "dcr-plan"
        finally:
            await client.close()

    asyncio.run(run())
    body = request_json(captured[0])
    assert body["scope"] == "directional_split"
    assert body["plan_hash"] == PLAN
    assert [call["data"] for call in body["envelope"]["depositWalletParams"]["calls"]] == [
        "0x1234",
        "0xabcd",
    ]


@pytest.mark.parametrize(
    "overrides",
    [{"router_calls": []}, {"router_calls": [{"to": "0x" + "11" * 20, "data": "0x1234"}]}],
)
def test_directional_execution_rejects_empty_or_wrong_target(overrides: dict[str, Any]) -> None:
    async def run() -> None:
        client = await make_deposit_client()
        try:
            plan = DirectionalSplitPlanResponse.parse_response(
                directional_payload(str(client.wallet), **overrides)
            )
            with pytest.raises(UserInputError):
                await combos.execute_collateral_return_plan(client._ctx, plan=plan)
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("scope", [None, "combos", "directional"])
def test_plan_preserves_scope_and_selects_response(scope: Any) -> None:
    from test_collateral_return import _plan_payload

    captured: list[httpx.Request] = []

    async def run() -> None:
        client = await make_deposit_client()

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            payload = (
                directional_payload(str(client.wallet), scope=scope)
                if scope == "directional"
                else _plan_payload(wallet=str(client.wallet))
            )
            return httpx.Response(200, json=payload)

        install_combos_handler(client, handler)
        try:
            plan = await combos.plan_collateral_return(client._ctx, scope=scope)
            assert plan.scope == scope or (scope == "combos" and plan.scope is None)
        finally:
            await client.close()

    asyncio.run(run())
    body = request_json(captured[0])
    assert ("scope" in body) == (scope is not None)
    if scope is not None:
        assert body["scope"] == scope


def test_sync_split_plan_and_execution_use_same_order_and_scope() -> None:
    captured: list[httpx.Request] = []
    client = make_sync_deposit_client()

    def relayer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"address": client._ctx.signer.address, "nonce": "3"})

    def service(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path.endswith("/plan"):
            return httpx.Response(200, json=directional_payload(str(client.wallet)))
        return httpx.Response(
            200, json={"state": "STATE_NEW", "transactionHash": None, "transactionID": "sync-dcr"}
        )

    install_sync_combos_handler(client, service)
    install_sync_relayer_handler(client, relayer)
    try:
        plan = combos.plan_split_sync(client._ctx, max_pusd_input=Decimal("2.5"))
        assert isinstance(plan, DirectionalSplitPlanResponse)
        handle = combos.execute_split_plan_sync(client._ctx, plan=plan)
        assert handle.transaction_id == "sync-dcr"
    finally:
        client.close()
    assert request_json(captured[0])["max_pusd_input"] == "2.5"
    body = request_json(captured[1])
    assert body["scope"] == "directional_split"
    assert [c["data"] for c in body["envelope"]["depositWalletParams"]["calls"]] == [
        "0x1234",
        "0xabcd",
    ]


def test_safe_directional_batch_uses_call_only_and_preserves_call_order() -> None:
    captured: list[httpx.Request] = []

    async def run() -> None:
        client = await make_safe_client()
        install_relayer_routes(
            client,
            [],
            {
                "/v1/account/transactions/params": {
                    "address": client._ctx.signer.address,
                    "nonce": "2",
                }
            },
        )

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(
                200,
                json={"state": "STATE_NEW", "transactionHash": None, "transactionID": "safe-dcr"},
            )

        install_combos_handler(client, handler)
        try:
            plan = DirectionalSplitPlanResponse.parse_response(
                directional_payload(str(client.wallet))
            )
            await combos.execute_split_plan(client._ctx, plan=plan)
        finally:
            await client.close()

    asyncio.run(run())
    envelope = request_json(captured[0])["envelope"]
    assert envelope["to"] == PRODUCTION_CONFIG.safe_multisend_call_only
    assert envelope["signatureParams"]["operation"] == "1"
    (inner,) = abi_decode(["bytes"], bytes.fromhex(envelope["data"][10:]))
    assert isinstance(inner, bytes)
    # Each CALL-only record is op1 + target20 + value32 + length32 + calldata2.
    assert inner[0] == 0 and inner[87] == 0
    assert inner[85:87] == bytes.fromhex("1234")
    assert inner[172:174] == bytes.fromhex("abcd")


@pytest.mark.parametrize("wallet_kind", ["safe", "session"])
def test_plan_rejects_unsupported_safe_config_or_session_before_submission(
    wallet_kind: str,
) -> None:
    async def run() -> None:
        client = await (make_safe_client() if wallet_kind == "safe" else make_session_client())
        if wallet_kind == "safe":
            client._ctx = dataclasses.replace(
                client._ctx,
                environment=with_environment_config(
                    PRODUCTION,
                    config=dataclasses.replace(PRODUCTION_CONFIG, safe_multisend_call_only=None),
                ),
            )
        try:
            plan = DirectionalSplitPlanResponse.parse_response(
                directional_payload(str(client.wallet))
            )
            with pytest.raises(UserInputError, match="MultiSendCallOnly|owner signer"):
                await combos.execute_split_plan(client._ctx, plan=plan)
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("estimated", [9_600_000, 9_600_001])
def test_proxy_directional_plan_respects_gas_ceiling(estimated: int) -> None:
    captured: list[httpx.Request] = []

    async def run() -> None:
        client = await make_proxy_client()
        install_relayer_routes(
            client,
            [],
            {
                "/v1/account/transactions/params": {
                    "address": client._ctx.signer.address,
                    "nonce": "2",
                }
            },
        )

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(
                200,
                json={"state": "STATE_NEW", "transactionHash": None, "transactionID": "proxy-dcr"},
            )

        install_combos_handler(client, handler)
        try:
            plan = DirectionalSplitPlanResponse.parse_response(
                directional_payload(str(client.wallet))
            )
            with patch.object(
                client._ctx.rpc, "eth_estimate_gas", AsyncMock(return_value=estimated)
            ):
                if estimated > 9_600_000:
                    with pytest.raises(UserInputError, match="gas ceiling"):
                        await combos.execute_split_plan(client._ctx, plan=plan)
                else:
                    await combos.execute_split_plan(client._ctx, plan=plan)
        finally:
            await client.close()

    asyncio.run(run())
    assert len(captured) == (0 if estimated > 9_600_000 else 1)
    if captured:
        assert request_json(captured[0])["envelope"]["signatureParams"]["gasLimit"] == str(
            estimated
        )


@pytest.mark.parametrize("scope", ["directional", "future_scope"])
def test_split_alias_rejects_wrong_scope_before_network(scope: Any) -> None:
    async def run() -> None:
        client = await make_deposit_client()
        try:
            with pytest.raises(UserInputError, match="scope"):
                await combos.plan_split(client._ctx, max_pusd_input=Decimal("1"), scope=scope)
        finally:
            await client.close()

    asyncio.run(run())


def test_directional_submit_preserves_stale_plan_conflict_without_retry() -> None:
    captured: list[httpx.Request] = []

    async def run() -> None:
        client = await make_deposit_client()
        install_relayer_routes(
            client,
            [],
            {
                "/v1/account/transactions/params": {
                    "address": client._ctx.signer.address,
                    "nonce": "2",
                }
            },
        )

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(409, json={"error": "fresh plan required: state changed"})

        install_combos_handler(client, handler)
        try:
            plan = DirectionalSplitPlanResponse.parse_response(
                directional_payload(str(client.wallet))
            )
            with pytest.raises(RequestRejectedError, match="fresh plan"):
                await combos.execute_split_plan(client._ctx, plan=plan)
        finally:
            await client.close()

    asyncio.run(run())
    assert len(captured) == 1


@pytest.mark.parametrize(
    "call",
    [
        {"to": "not-an-address", "data": "0x1234"},
        {"to": PRODUCTION_CONFIG.protocol_v2_router, "data": "not-calldata"},
        {"to": PRODUCTION_CONFIG.protocol_v2_router, "data": "0x123"},
    ],
)
def test_directional_plan_rejects_malformed_router_calls(call: dict[str, str]) -> None:
    with pytest.raises(UnexpectedResponseError):
        DirectionalSplitPlanResponse.parse_response(
            directional_payload("0x" + "11" * 20, router_calls=[call])
        )


def test_directional_submit_unknown_operation_is_not_interpreted_and_not_retried_on_transport() -> (
    None
):
    from polymarket.errors import TransportError

    captured: list[httpx.Request] = []

    async def run() -> None:
        client = await make_deposit_client()
        install_relayer_routes(
            client,
            [],
            {
                "/v1/account/transactions/params": {
                    "address": client._ctx.signer.address,
                    "nonce": "3",
                }
            },
        )

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            raise httpx.ReadTimeout("outcome unknown", request=request)

        install_combos_handler(client, handler)
        try:
            plan = DirectionalSplitPlanResponse.parse_response(
                directional_payload(
                    str(client.wallet),
                    operations=[
                        {
                            "kind": "future_directional",
                            "event_id": EVENT,
                            "amount": "1",
                            "pusd_out": "0",
                        }
                    ],
                )
            )
            with pytest.raises(TransportError):
                await combos.execute_split_plan(client._ctx, plan=plan)
        finally:
            await client.close()

    asyncio.run(run())
    assert len(captured) == 1
    assert [
        c["data"] for c in request_json(captured[0])["envelope"]["depositWalletParams"]["calls"]
    ] == ["0x1234", "0xabcd"]


@pytest.mark.parametrize("invalid", [None, "", 1, 1.0, "1.5"])
def test_split_budget_requires_decimal_input(invalid: Any) -> None:
    with pytest.raises(UserInputError):
        combos.build_collateral_return_plan_request(
            wallet="0x" + "11" * 20, scope="directional_split", max_pusd_input=invalid
        )


def test_split_alias_rejects_combo_plan_at_runtime() -> None:
    from test_collateral_return import _plan_payload

    from polymarket.models.collateral_return import CollateralReturnPlanResponse

    async def run() -> None:
        client = await make_deposit_client()
        try:
            plan = CollateralReturnPlanResponse.parse_response(
                _plan_payload(wallet=str(client.wallet))
            )
            with pytest.raises(UserInputError, match="scope"):
                await combos.execute_split_plan(client._ctx, plan=plan)  # pyright: ignore[reportArgumentType]
        finally:
            await client.close()

    asyncio.run(run())


def test_directional_plan_keeps_uint256_scale_amounts_exact() -> None:
    wire_amount = str((1 << 256) - 1)
    expected = Decimal((0, tuple(int(digit) for digit in wire_amount), -6))
    plan = DirectionalSplitPlanResponse.parse_response(
        directional_payload(
            "0x" + "11" * 20,
            operations=[
                {
                    "kind": "split_directional",
                    "event_id": EVENT,
                    "amount": wire_amount,
                    "pusd_out": "0",
                    "pusd_in": wire_amount,
                }
            ],
            required_positions=[{"position_id": "42", "amount": wire_amount}],
        )
    )
    assert plan.operations[0].amount == expected
    assert plan.operations[0].pusd_in == expected
    assert plan.required_positions[0].amount == expected

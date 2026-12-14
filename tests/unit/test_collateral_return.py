# pyright: reportPrivateUsage=false
import asyncio
import dataclasses
import inspect
import json
from decimal import Decimal
from typing import Any, get_type_hints
from urllib.parse import urlparse

import httpx
import pytest
from _relayer_helpers import (
    install_combos_handler,
    install_combos_routes,
    install_relayer_routes,
    install_sync_combos_handler,
    install_sync_relayer_handler,
    make_deposit_client,
    make_eoa_client,
    make_session_client,
    make_sync_deposit_client,
    request_json,
)

from polymarket import (
    CollateralReturnOperationKind,
    CollateralReturnPlanResponse,
    CollateralReturnScope,
    DirectionalCollateralReturnPlanResponse,
    to_market_condition_id,
)
from polymarket._internal.actions.relayer.directional import (
    parse_merge_directional_pair,
    parse_split_directional_pair,
)
from polymarket._internal.environment import (
    PRODUCTION_CONFIG,
    with_environment_config,
)
from polymarket.environments import PRODUCTION
from polymarket.errors import (
    RequestRejectedError,
    UnexpectedResponseError,
    UserInputError,
)
from polymarket.models.collateral_return import (
    CollateralReturnOperation,
    CollateralReturnPositionAmount,
)

_PLAN_HASH = "0x" + "ab" * 32
_ROUTER_DATA = "0x" + "1234" * 8
_CONDITION_ID = "0x03" + "cd" * 30
_EVENT_ID = "0x" + "ee" * 32
_OTHER_WALLET = "0x1111111111111111111111111111111111111111"
_POSITIONS_SUBMIT_PATH = "/v1/positions/plan/submit"
_NONCE_PATH = "/v1/wallets/execute-params"

_SUBMIT_OK = {
    "state": "STATE_NEW",
    "transactionHash": None,
    "transactionID": "tx-collateral-return",
}


def _plan_payload(*, wallet: str, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "plan_hash": _PLAN_HASH,
        "chain_id": 137,
        "wallet": wallet,
        "block_number": "78123456",
        "starting_pusd": "18.983692",
        "net_pusd_out": "1",
        "final_pusd": "19.983692",
        "required_pusd_input": "0.5",
        "operations": [
            {"kind": "merge", "condition_id": _CONDITION_ID + "00", "amount": "1000000"},
            {"kind": "redeem", "position_id": "42", "condition_index": 2, "amount": "500000"},
        ],
        "operation_count": 2,
        "truncated": False,
        "estimated_cost": 7,
        "required_positions": [{"position_id": "42", "amount": "1000000"}],
        "position_summary": {
            "consumed": [{"position_id": "42", "amount": "1000000"}],
            "created": [],
        },
        "candidate_position_ids": ["42"],
        "router_call": {
            "to": PRODUCTION_CONFIG.protocol_v2_router,
            "data": _ROUTER_DATA,
        },
    }
    payload.update(overrides)
    return payload


def _nonce_route(client: Any, nonce: str = "0") -> dict[str, Any]:
    return {_NONCE_PATH: {"address": client._ctx.signer.address, "nonce": nonce}}


def test_plan_parses_wire_shape() -> None:
    plan = CollateralReturnPlanResponse.parse_response(_plan_payload(wallet=_OTHER_WALLET))

    assert plan.block_number == 78123456
    assert plan.net_pusd_out == Decimal("1")
    assert plan.operation_count == 2
    assert plan.estimated_cost == 7
    assert plan.candidate_position_ids == ("42",)
    merge = plan.operations[0]
    assert merge.kind is CollateralReturnOperationKind.MERGE
    assert merge.condition_id == _CONDITION_ID  # outcome-suffixed wire id is normalized
    assert merge.amount == Decimal("1")  # e6 base units scaled to collateral units


def test_decimal_fields_expose_canonical_annotations() -> None:
    affected_fields = (
        (CollateralReturnOperation, ("amount",)),
        (CollateralReturnPositionAmount, ("amount",)),
        (
            CollateralReturnPlanResponse,
            ("starting_pusd", "net_pusd_out", "final_pusd", "required_pusd_input"),
        ),
    )

    for model, fields in affected_fields:
        hints = get_type_hints(model, include_extras=True)
        parameters = inspect.signature(model).parameters
        for field in fields:
            assert hints[field] is Decimal
            assert parameters[field].annotation is Decimal


def test_plan_parses_unknown_kinds_as_plain_strings() -> None:
    plan = CollateralReturnPlanResponse.parse_response(
        _plan_payload(
            wallet=_OTHER_WALLET,
            operations=[
                {"kind": "quantum_fold", "amount": "1"},
                {"kind": "merge_on_event", "event_id": _EVENT_ID, "amount": "2000000"},
            ],
        )
    )

    unknown, on_event = plan.operations
    assert unknown.kind == "quantum_fold"
    assert not isinstance(unknown.kind, CollateralReturnOperationKind)
    assert on_event.kind is CollateralReturnOperationKind.MERGE_ON_EVENT


@pytest.mark.parametrize(
    ("wire_amount", "expected"),
    [
        ("0", Decimal("0.000000")),
        ("1", Decimal("0.000001")),
        ("1000001", Decimal("1.000001")),
        # Longer than the default 28-digit decimal context.
        ("1" + "0" * 30 + "1", Decimal("1" + "0" * 25 + ".000001")),
    ],
)
def test_plan_parses_base_unit_amount_edges(wire_amount: str, expected: Decimal) -> None:
    plan = CollateralReturnPlanResponse.parse_response(
        _plan_payload(
            wallet=_OTHER_WALLET,
            operations=[{"kind": "merge", "amount": wire_amount}],
            required_positions=[{"position_id": "42", "amount": wire_amount}],
        )
    )

    assert plan.operations[0].amount == expected
    assert plan.required_positions[0].amount == expected


@pytest.mark.parametrize("amount", ["1.5", "-1000000", "+1000000", "1e6", 1000000, True])
def test_plan_rejects_malformed_base_unit_amounts(amount: object) -> None:
    with pytest.raises(UnexpectedResponseError):
        CollateralReturnPlanResponse.parse_response(
            _plan_payload(wallet=_OTHER_WALLET, operations=[{"kind": "merge", "amount": amount}])
        )


def test_plan_keeps_strict_decimal_strings_distinct_from_base_units() -> None:
    plan = CollateralReturnPlanResponse.parse_response(
        _plan_payload(wallet=_OTHER_WALLET, starting_pusd="-1.5")
    )

    assert plan.starting_pusd == Decimal("-1.5")

    with pytest.raises(UnexpectedResponseError):
        CollateralReturnPlanResponse.parse_response(
            _plan_payload(
                wallet=_OTHER_WALLET,
                operations=[{"kind": "merge", "amount": "-1.5"}],
            )
        )


def test_plan_requires_service_fields() -> None:
    payload = _plan_payload(wallet=_OTHER_WALLET)
    del payload["operations"]

    with pytest.raises(UnexpectedResponseError):
        CollateralReturnPlanResponse.parse_response(payload)


def test_plan_tolerates_missing_position_summary() -> None:
    payload = _plan_payload(
        wallet=_OTHER_WALLET,
        operations=[],
        operation_count=0,
        required_positions=[],
        candidate_position_ids=[],
    )
    del payload["position_summary"]

    plan = CollateralReturnPlanResponse.parse_response(payload)

    assert plan.position_summary.consumed == ()
    assert plan.position_summary.created == ()


def test_execute_submits_router_call_for_deposit_wallet() -> None:
    submit_captured: list[httpx.Request] = []

    async def run() -> None:
        client = await make_deposit_client()
        install_relayer_routes(client, [], _nonce_route(client))
        install_combos_routes(client, submit_captured, {_POSITIONS_SUBMIT_PATH: _SUBMIT_OK})
        plan = CollateralReturnPlanResponse.parse_response(_plan_payload(wallet=str(client.wallet)))
        try:
            handle = await client.execute_plan(plan=plan)
            assert handle.transaction_id == "tx-collateral-return"
        finally:
            await client.close()

    asyncio.run(run())
    body = request_json(submit_captured[0])
    assert body["plan_hash"] == _PLAN_HASH
    assert body["envelope"]["type"] == "WALLET"
    assert body["envelope"]["depositWalletParams"]["calls"] == [
        {
            "target": PRODUCTION_CONFIG.protocol_v2_router,
            "value": "0",
            "data": _ROUTER_DATA,
        }
    ]


def test_sync_execute_submits_router_call_for_deposit_wallet() -> None:
    submit_captured: list[httpx.Request] = []

    def relayer_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"address": "0x0", "nonce": "9"}, request=request)

    def submit_handler(request: httpx.Request) -> httpx.Response:
        submit_captured.append(request)
        return httpx.Response(200, json=_SUBMIT_OK, request=request)

    client = make_sync_deposit_client()
    install_sync_relayer_handler(client, relayer_handler)
    install_sync_combos_handler(client, submit_handler)
    plan = CollateralReturnPlanResponse.parse_response(_plan_payload(wallet=str(client.wallet)))
    try:
        handle = client.execute_plan(plan=plan)
        assert handle.transaction_id == "tx-collateral-return"
    finally:
        client.close()

    assert len(submit_captured) == 1  # submit body shape is asserted by the async twin


def test_plan_and_execute_reject_eoa_wallets() -> None:
    async def run() -> None:
        client = await make_eoa_client()
        plan = CollateralReturnPlanResponse.parse_response(_plan_payload(wallet=str(client.wallet)))
        try:
            with pytest.raises(UserInputError, match="EOA"):
                await client.plan_collateral_return()
            with pytest.raises(UserInputError, match="EOA"):
                await client.execute_plan(plan=plan)
        finally:
            await client.close()

    asyncio.run(run())


def test_execute_rejects_mismatched_plans() -> None:
    async def run() -> None:
        client = await make_deposit_client()
        wallet = str(client.wallet)
        try:
            with pytest.raises(UserInputError, match="does not match"):
                await client.execute_plan(
                    plan=CollateralReturnPlanResponse.parse_response(
                        _plan_payload(wallet=_OTHER_WALLET)
                    )
                )
            with pytest.raises(UserInputError, match="chain id"):
                await client.execute_plan(
                    plan=CollateralReturnPlanResponse.parse_response(
                        _plan_payload(wallet=wallet, chain_id=80002)
                    )
                )
        finally:
            await client.close()

    asyncio.run(run())


def test_execute_does_not_retry_plan_rejections() -> None:
    submit_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal submit_count
        submit_count += 1
        return httpx.Response(
            409, json={"error": "fresh plan required: state changed"}, request=request
        )

    async def run() -> None:
        client = await make_deposit_client()
        install_relayer_routes(client, [], _nonce_route(client))
        install_combos_handler(client, handler)
        plan = CollateralReturnPlanResponse.parse_response(_plan_payload(wallet=str(client.wallet)))
        try:
            with pytest.raises(RequestRejectedError, match="fresh plan required") as excinfo:
                await client.execute_plan(plan=plan)
            assert excinfo.value.status == 409
        finally:
            await client.close()

    asyncio.run(run())
    assert submit_count == 1


def test_execute_resubmits_with_fresh_nonce_on_transient_wallet_busy() -> None:
    relayer_captured: list[httpx.Request] = []
    submit_bodies: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        submit_bodies.append(json.loads(request.content.decode("utf-8")))
        if len(submit_bodies) == 1:
            return httpx.Response(
                400, json={"error": "wallet busy with an active action"}, request=request
            )
        return httpx.Response(200, json=_SUBMIT_OK, request=request)

    async def run() -> None:
        client = await make_deposit_client()
        client._ctx = dataclasses.replace(
            client._ctx,
            environment=with_environment_config(
                PRODUCTION,
                config=dataclasses.replace(PRODUCTION_CONFIG, relayer_poll_frequency_ms=0),
            ),
        )
        install_relayer_routes(client, relayer_captured, _nonce_route(client, nonce="5"))
        install_combos_handler(client, handler)
        plan = CollateralReturnPlanResponse.parse_response(_plan_payload(wallet=str(client.wallet)))
        try:
            handle = await client.execute_plan(plan=plan)
            assert handle.transaction_id == "tx-collateral-return"
        finally:
            await client.close()

    asyncio.run(run())
    assert len(submit_bodies) == 2
    nonce_fetches = [
        request for request in relayer_captured if urlparse(str(request.url)).path == _NONCE_PATH
    ]
    assert len(nonce_fetches) == 2


def test_execute_self_heals_with_nonce_from_submit_error() -> None:
    submit_bodies: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        submit_bodies.append(json.loads(request.content.decode("utf-8")))
        if len(submit_bodies) == 1:
            return httpx.Response(
                400,
                json={"error": "batch nonce 9 does not match on-chain nonce 2"},
                request=request,
            )
        return httpx.Response(200, json=_SUBMIT_OK, request=request)

    async def run() -> None:
        client = await make_deposit_client()
        install_relayer_routes(client, [], _nonce_route(client, nonce="9"))
        install_combos_handler(client, handler)
        plan = CollateralReturnPlanResponse.parse_response(_plan_payload(wallet=str(client.wallet)))
        try:
            handle = await client.execute_plan(plan=plan)
            assert handle.transaction_id == "tx-collateral-return"
        finally:
            await client.close()

    asyncio.run(run())
    assert len(submit_bodies) == 2
    assert submit_bodies[1]["envelope"]["nonce"] == "2"


def test_sync_execute_self_heals_with_nonce_from_submit_error() -> None:
    submit_bodies: list[Any] = []

    def relayer_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"address": "0x0", "nonce": "9"}, request=request)

    def submit_handler(request: httpx.Request) -> httpx.Response:
        submit_bodies.append(json.loads(request.content.decode("utf-8")))
        if len(submit_bodies) == 1:
            return httpx.Response(
                400,
                json={"error": "batch nonce 9 does not match on-chain nonce 2"},
                request=request,
            )
        return httpx.Response(200, json=_SUBMIT_OK, request=request)

    client = make_sync_deposit_client()
    install_sync_relayer_handler(client, relayer_handler)
    install_sync_combos_handler(client, submit_handler)
    plan = CollateralReturnPlanResponse.parse_response(_plan_payload(wallet=str(client.wallet)))
    try:
        handle = client.execute_plan(plan=plan)
        assert handle.transaction_id == "tx-collateral-return"
    finally:
        client.close()

    assert len(submit_bodies) == 2
    assert submit_bodies[1]["envelope"]["nonce"] == "2"


_POSITIONS_PLAN_PATH = "/v1/positions/plan"
_DIRECTIONAL_EVENT_ID = "0x044f3ac2e5a585735d4292855e9eb6b238000600000000000000000000"
_OTHER_DIRECTIONAL_EVENT_ID = "0x044f3ac2e5a585735d4292855e9eb6b238000700000000000000000000"


def _threshold_condition_id(line: int, event_id: str = _DIRECTIONAL_EVENT_ID) -> str:
    return f"{event_id}{0x8000 | line:04x}"


def _position_id(condition_id: str, outcome_index: int) -> str:
    return str(int(condition_id + "00", 16) | outcome_index)


_ABOVE_LINE_1 = _position_id(_threshold_condition_id(1), 0)
_BELOW_LINE_1 = _position_id(_threshold_condition_id(1), 1)
_BELOW_LINE_2 = _position_id(_threshold_condition_id(2), 1)


def _directional_plan_payload(*, wallet: str, scope: str, **overrides: object) -> dict[str, object]:
    call = {"to": PRODUCTION_CONFIG.protocol_v2_router, "data": _ROUTER_DATA}
    payload: dict[str, object] = {
        "plan_hash": _PLAN_HASH,
        "chain_id": 137,
        "wallet": wallet,
        "scope": scope,
        "block_number": "78123456",
        "starting_pusd": "18.983692",
        "net_pusd_out": "-1",
        "final_pusd": "17.983692",
        "required_pusd_input": "1",
        "operations": [
            {
                "kind": "split_directional",
                "event_id": _DIRECTIONAL_EVENT_ID + "000000",
                "low_line": 1,
                "high_line": 2,
                "amount": "1000000",
                "pusd_out": "0",
                "pusd_in": "1000000",
                "source_merge": {
                    "transaction_hash": "0x" + "ab" * 32,
                    "log_index": 3,
                    "original_amount": "5000000",
                    "outstanding_amount": "2000000",
                },
            }
        ],
        "operation_count": 1,
        "truncated": False,
        "estimated_cost": 7,
        "required_positions": [],
        "position_summary": {"consumed": [], "created": []},
        "candidate_position_ids": [],
        "router_calls": [call, call],
    }
    payload.update(overrides)
    return payload


def test_plan_combo_return_uses_the_positions_plan_route() -> None:
    captured: list[httpx.Request] = []

    async def run() -> CollateralReturnPlanResponse:
        client = await make_deposit_client()
        install_combos_routes(
            client,
            captured,
            {_POSITIONS_PLAN_PATH: _plan_payload(wallet=str(client.wallet))},
        )
        try:
            return await client.plan_collateral_return()
        finally:
            await client.close()

    plan = asyncio.run(run())
    assert captured[0].url.path == _POSITIONS_PLAN_PATH
    assert request_json(captured[0]) == {
        "wallet": str(plan.wallet),
        "operation": "collateral_return",
        "scope": "combo",
    }


def test_plan_directional_return_uses_the_positions_plan_route() -> None:
    captured: list[httpx.Request] = []

    async def run() -> DirectionalCollateralReturnPlanResponse:
        client = await make_deposit_client()
        install_combos_routes(
            client,
            captured,
            {
                _POSITIONS_PLAN_PATH: _directional_plan_payload(
                    wallet=str(client.wallet), scope="directional"
                )
            },
        )
        try:
            return await client.plan_collateral_return(scope="directional")
        finally:
            await client.close()

    plan = asyncio.run(run())
    assert captured[0].url.path == _POSITIONS_PLAN_PATH
    assert request_json(captured[0]) == {
        "wallet": str(plan.wallet),
        "operation": "collateral_return",
        "scope": "directional",
    }
    assert plan.scope is CollateralReturnScope.DIRECTIONAL


def test_plan_directional_split_scopes_the_plan_to_the_condition_event() -> None:
    captured: list[httpx.Request] = []

    async def run() -> DirectionalCollateralReturnPlanResponse:
        client = await make_deposit_client()
        install_combos_routes(
            client,
            captured,
            {
                _POSITIONS_PLAN_PATH: _directional_plan_payload(
                    wallet=str(client.wallet), scope="directional_split"
                )
            },
        )
        try:
            # A bytes32 condition with a zero final byte is accepted too.
            return await client.plan_directional_split(
                max_spend="0.000001", condition_id=_threshold_condition_id(1) + "00"
            )
        finally:
            await client.close()

    plan = asyncio.run(run())
    body = request_json(captured[0])
    assert captured[0].url.path == _POSITIONS_PLAN_PATH
    assert body["operation"] == "split"
    assert body["scope"] == "directional"
    assert body["event_id"] == _DIRECTIONAL_EVENT_ID + "000000"
    assert Decimal(body["max_pusd_input"]) == Decimal("0.000001")
    assert plan.scope is CollateralReturnScope.DIRECTIONAL_SPLIT
    assert plan.operations[0].event_id == _DIRECTIONAL_EVENT_ID
    assert plan.operations[0].kind is CollateralReturnOperationKind.SPLIT_DIRECTIONAL
    source = plan.operations[0].source_merge
    assert source is not None
    assert source.log_index == 3
    assert source.original_amount == Decimal(5)
    assert source.outstanding_amount == Decimal(2)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"max_spend": 1, "condition_id": _CONDITION_ID}, "directional"),
        ({"max_spend": "0.0000019"}, "at most six decimal places"),
        ({"max_spend": 0.1 + 0.2}, "at most six decimal places"),
        ({"max_spend": 10**21}, "at most"),
        ({"max_spend": True}, "max_spend"),
    ],
)
def test_plan_directional_split_rejects_invalid_requests(
    kwargs: dict[str, Any], message: str
) -> None:
    async def run() -> None:
        client = await make_deposit_client()
        try:
            with pytest.raises(UserInputError, match=message):
                await client.plan_directional_split(**kwargs)
        finally:
            await client.close()

    asyncio.run(run())


def test_directional_splits_require_an_owner_signer() -> None:
    async def run() -> None:
        client = await make_session_client()
        try:
            with pytest.raises(UserInputError, match="owner signer"):
                await client.plan_directional_split(max_spend=1)
            with pytest.raises(UserInputError, match="owner signer"):
                await client.split_position(
                    above_position_id=_ABOVE_LINE_1,
                    below_position_id=_BELOW_LINE_2,
                    amount=1_000_000,
                )
        finally:
            await client.close()

    asyncio.run(run())


def test_split_and_merge_accept_exactly_one_position_form() -> None:
    async def run() -> None:
        client = await make_deposit_client()
        try:
            with pytest.raises(UserInputError, match="exactly one"):
                await client.split_position(  # type: ignore[call-overload]
                    condition_id=_threshold_condition_id(1),
                    above_position_id=_ABOVE_LINE_1,
                    below_position_id=_BELOW_LINE_2,
                    amount=1,
                )
            with pytest.raises(UserInputError, match="exactly one"):
                await client.merge_positions(  # type: ignore[call-overload]
                    legs=["1", "2"],
                    above_position_id=_ABOVE_LINE_1,
                    below_position_id=_BELOW_LINE_2,
                )
            with pytest.raises(UserInputError, match="both above_position_id"):
                await client.merge_positions(above_position_id=_ABOVE_LINE_1)  # type: ignore[call-overload]
            with pytest.raises(UserInputError, match="amount is required"):
                await client.merge_positions(condition_id=_threshold_condition_id(1))  # type: ignore[call-overload]
            with pytest.raises(UserInputError, match="scope"):
                await client.plan_collateral_return(scope="split")  # type: ignore[call-overload]
        finally:
            await client.close()

    asyncio.run(run())


def test_execute_plan_submits_every_directional_call_with_the_plan_scope() -> None:
    submit_captured: list[httpx.Request] = []

    async def run() -> None:
        client = await make_deposit_client()
        install_relayer_routes(client, [], _nonce_route(client))
        install_combos_routes(client, submit_captured, {_POSITIONS_SUBMIT_PATH: _SUBMIT_OK})
        plan = DirectionalCollateralReturnPlanResponse.parse_response(
            _directional_plan_payload(wallet=str(client.wallet), scope="directional")
        )
        empty = DirectionalCollateralReturnPlanResponse.parse_response(
            _directional_plan_payload(
                wallet=str(client.wallet), scope="directional", router_calls=[]
            )
        )
        try:
            with pytest.raises(UserInputError, match="no calls to execute"):
                await client.execute_plan(plan=empty)
            handle = await client.execute_plan(plan=plan)
            assert handle.transaction_id == "tx-collateral-return"
        finally:
            await client.close()

    asyncio.run(run())
    assert submit_captured[0].url.path == _POSITIONS_SUBMIT_PATH
    body = request_json(submit_captured[0])
    assert body["plan_hash"] == _PLAN_HASH
    assert body["scope"] == "directional"
    assert len(body["envelope"]["depositWalletParams"]["calls"]) == 2


def test_split_directional_pair_requires_an_explicit_amount() -> None:
    pair = parse_split_directional_pair(
        above_position_id=_ABOVE_LINE_1, below_position_id=_BELOW_LINE_2, amount=1_000_000
    )
    assert (pair.event_id, pair.low_line, pair.high_line) == (_DIRECTIONAL_EVENT_ID, 1, 2)
    assert pair.amount == 1_000_000

    for amount in ("max", 0, -1, True, 1.5, None):
        with pytest.raises(UserInputError, match="amount"):
            parse_split_directional_pair(
                above_position_id=_ABOVE_LINE_1, below_position_id=_BELOW_LINE_2, amount=amount
            )


def test_merge_directional_pair_accepts_max() -> None:
    pair = parse_merge_directional_pair(
        above_position_id=_ABOVE_LINE_1, below_position_id=_BELOW_LINE_2, amount="max"
    )
    assert pair.amount == "max"

    with pytest.raises(UserInputError, match="amount"):
        parse_merge_directional_pair(
            above_position_id=_ABOVE_LINE_1, below_position_id=_BELOW_LINE_2, amount="all"
        )


@pytest.mark.parametrize(
    ("above", "below"),
    [
        # BELOW must sit on a higher line than ABOVE.
        (_ABOVE_LINE_1, _BELOW_LINE_1),
        # Both positions must belong to one event.
        (
            _ABOVE_LINE_1,
            _position_id(_threshold_condition_id(2, _OTHER_DIRECTIONAL_EVENT_ID), 1),
        ),
        # The outcomes are swapped.
        (_BELOW_LINE_1, _position_id(_threshold_condition_id(2), 0)),
        # A bucket position is not a threshold position.
        (_position_id(f"{_DIRECTIONAL_EVENT_ID}0001", 0), _BELOW_LINE_2),
    ],
)
def test_directional_pair_rejects_positions_that_do_not_form_a_pair(above: str, below: str) -> None:
    with pytest.raises(UserInputError):
        parse_merge_directional_pair(above_position_id=above, below_position_id=below, amount="max")


def test_market_condition_id_pads_only_valid_directional_conditions() -> None:
    condition_id = _threshold_condition_id(1)
    assert to_market_condition_id(condition_id) == condition_id + "00"
    # Line 9 does not exist in a six-bucket event.
    with pytest.raises(TypeError):
        to_market_condition_id(_threshold_condition_id(9))

# pyright: reportPrivateUsage=false
import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from _relayer_helpers import (
    install_relayer_routes,
    install_rpc_handler,
    install_sync_rpc_handler,
    make_deposit_client,
    make_eoa_client,
    make_rpc_handler,
    make_sync_deposit_client,
)
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_utils.crypto import keccak

from polymarket._internal.actions.relayer.directional import (
    build_compose_threshold_call,
    build_convert_position_call,
    build_decompose_threshold_call,
    build_merge_directional_call,
    build_merge_directional_call_sync,
    build_merge_event_positions_call,
    build_split_directional_call,
    build_split_directional_call_sync,
    build_split_event_positions_call,
    event_yes_position_ids,
    read_directional_position_balances,
    resolve_directional_pair,
    threshold_basket_position_ids,
)
from polymarket._internal.actions.relayer.positions import (
    resolve_directional_condition_position_context,
)
from polymarket.errors import UnexpectedResponseError, UserInputError
from polymarket.transactions import EoaTransactionHandle, GaslessTransactionHandle
from polymarket.types import EvmAddress

EVENT = "0x0400112233445566778899aabbccddeeff000400000000000000000102"
LOW = str(int(f"{EVENT}800100", 16))
HIGH = str(int(f"{EVENT}800301", 16))


def _rpc(
    balances: dict[str, int], collateral: int = 100
) -> tuple[Callable[[httpx.Request], httpx.Response], list[dict[str, Any]]]:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        data = bytes.fromhex(body["params"][0]["data"][2:])
        if data[:4] == keccak(b"balanceOf(address)")[:4]:
            result = abi_encode(["uint256"], [collateral])
        elif data[:4] == keccak(b"balanceOf(address,uint256)")[:4]:
            _, token_id = abi_decode(["address", "uint256"], data[4:])
            result = abi_encode(["uint256"], [balances.get(str(token_id), 0)])
        else:
            _, ids = abi_decode(["address[]", "uint256[]"], data[4:])
            result = abi_encode(["uint256[]"], [[balances.get(str(item), 0) for item in ids]])
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": "0x" + result.hex()},
            request=request,
        )

    return handler, captured


def test_pair_validation_and_baskets_do_not_need_market_metadata() -> None:
    assert resolve_directional_pair(LOW, HIGH) == resolve_directional_pair(HIGH, LOW)
    pair = resolve_directional_pair(HIGH, LOW)
    assert (pair.event_id, pair.low_line, pair.high_line) == (EVENT, 1, 3)
    assert event_yes_position_ids(EVENT) == [
        str(int(f"{EVENT}{index:04x}00", 16)) for index in range(5)
    ]
    assert threshold_basket_position_ids(EVENT, 2, "below") == [
        str(int(f"{EVENT}{index:04x}00", 16)) for index in (0, 1, 4)
    ]
    for bad in (LOW, str(int(f"{EVENT}000100", 16)), str(int(f"{EVENT}800101", 16)), "123"):
        with pytest.raises(UserInputError):
            resolve_directional_pair(LOW, bad)


def test_sync_and_async_pair_builders_use_fresh_balances_and_cap_split_by_collateral() -> None:
    middle = [str(int(f"{EVENT}{index:04x}00", 16)) for index in (1, 2)]
    balances = {LOW: 9, HIGH: 7, middle[0]: 8, middle[1]: 6}
    handler, captured = _rpc(balances, collateral=4)
    with make_sync_deposit_client() as client:
        install_sync_rpc_handler(client, handler)
        merge = build_merge_directional_call_sync(client._ctx, HIGH, LOW)
        split = build_split_directional_call_sync(client._ctx, LOW, HIGH)
    assert abi_decode(
        ["bytes29", "uint256", "uint256", "uint256"], bytes.fromhex(merge.data[10:])
    ) == (bytes.fromhex(EVENT[2:]), 1, 3, 7)
    assert (
        abi_decode(["bytes29", "uint256", "uint256", "uint256"], bytes.fromhex(split.data[10:]))[-1]
        == 4
    )

    async def run() -> None:
        client = await make_deposit_client()
        install_rpc_handler(client, handler)
        try:
            assert await build_merge_directional_call(client._ctx, LOW, HIGH) == merge
            assert await build_split_directional_call(client._ctx, HIGH, LOW) == split
            with pytest.raises(UserInputError, match="available|balance"):
                await build_split_directional_call(client._ctx, LOW, HIGH, 5)
        finally:
            await client.close()

    asyncio.run(run())
    assert captured


def test_event_merge_includes_void_and_threshold_below_includes_void() -> None:
    balances = {str(int(f"{EVENT}{index:04x}00", 16)): 8 for index in range(5)}
    balances[str(int(f"{EVENT}000400", 16))] = 3
    handler, _ = _rpc(balances)

    async def run() -> None:
        client = await make_deposit_client()
        install_rpc_handler(client, handler)
        try:
            merged = await build_merge_event_positions_call(client._ctx, event_id=EVENT)
            composed = await build_compose_threshold_call(
                client._ctx, event_id=EVENT, line=2, side="below", amount="max"
            )
            assert int(merged.data[-64:], 16) == 3
            assert int(composed.data[-64:], 16) == 3
        finally:
            await client.close()

    asyncio.run(run())


def test_void_no_conversion_and_threshold_decomposition_use_exact_input_balance() -> None:
    void_no = str(int(f"{EVENT}000401", 16))
    below = str(int(f"{EVENT}800201", 16))
    handler, _ = _rpc({void_no: 12, below: 5})

    async def run() -> None:
        client = await make_deposit_client()
        install_rpc_handler(client, handler)
        try:
            converted = await build_convert_position_call(client._ctx, position_id=void_no)
            assert abi_decode(
                ["bytes29", "uint16", "uint256"], bytes.fromhex(converted.data[10:])
            ) == (bytes.fromhex(EVENT[2:]), 4, 12)
            decomposed = await build_decompose_threshold_call(
                client._ctx, event_id=EVENT, line=2, side="below", amount="max"
            )
            assert abi_decode(
                ["bytes29", "uint256", "uint8", "uint256"], bytes.fromhex(decomposed.data[10:])
            ) == (bytes.fromhex(EVENT[2:]), 2, 1, 5)
            with pytest.raises(UserInputError):
                await build_convert_position_call(client._ctx, position_id=below)
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("amount", [0, -1, True, 1 << 256, "max"])
def test_event_split_rejects_invalid_explicit_amount_without_rpc(amount: Any) -> None:
    with make_sync_deposit_client() as client, pytest.raises(UserInputError):
        build_split_event_positions_call(client._ctx, event_id=EVENT, amount=amount)


def test_exact_directional_conditions_resolve_locally() -> None:
    address = EvmAddress("0x0000000000000000000000000000000000000001")
    for descriptor in ("0001", "0004", "8002"):
        context = resolve_directional_condition_position_context(f"{EVENT}{descriptor}", address)
        assert context is not None
        assert context.protocol == "v2"
        assert context.market_id is None
        assert context.token_ids == tuple(
            str(int(f"{EVENT}{descriptor}{side:02x}", 16)) for side in (0, 1)
        )
    assert resolve_directional_condition_position_context("0x" + "11" * 32, address) is None
    assert resolve_directional_condition_position_context("0x04" + "11" * 31, address) is None


@pytest.mark.parametrize("wallet_type", ["eoa", "deposit"])
def test_public_pair_operations_keep_existing_eoa_and_gasless_execution_paths(
    wallet_type: str,
) -> None:
    buckets = {str(int(f"{EVENT}{index:04x}00", 16)): 8 for index in range(5)}
    rpc_handler, _ = _rpc({**buckets, LOW: 9, HIGH: 7}, collateral=4)
    broadcast = make_rpc_handler()
    submitted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "eth_call":
            return rpc_handler(request)
        return broadcast(request)

    async def run() -> None:
        client = await make_eoa_client() if wallet_type == "eoa" else await make_deposit_client()
        install_rpc_handler(client, handler)
        install_relayer_routes(
            client,
            submitted,
            {
                "/v1/account/transactions/params": {
                    "address": client._ctx.signer.address,
                    "nonce": "0",
                },
                "/submit": {
                    "state": "STATE_NEW",
                    "transactionHash": None,
                    "transactionID": "dcr-direct",
                },
            },
        )
        try:
            merge = await client.merge_directional(HIGH, LOW)
            split = await client.split_directional(LOW, HIGH, amount=3)
            expected = EoaTransactionHandle if wallet_type == "eoa" else GaslessTransactionHandle
            assert isinstance(merge, expected)
            assert isinstance(split, expected)
        finally:
            await client.close()

    asyncio.run(run())
    if wallet_type == "eoa":
        assert submitted == []
    else:
        bodies = [
            json.loads(request.content) for request in submitted if request.url.path == "/submit"
        ]
        assert len(bodies) == 2
        calls = [body["depositWalletParams"]["calls"][0] for body in bodies]
        assert calls[0]["data"].startswith(
            "0x" + keccak(b"mergeDirectional(bytes29,uint256,uint256,uint256)")[:4].hex()
        )
        assert calls[1]["data"].startswith(
            "0x" + keccak(b"splitDirectional(bytes29,uint256,uint256,uint256)")[:4].hex()
        )
        assert int(calls[0]["data"][-64:], 16) == 7
        assert int(calls[1]["data"][-64:], 16) == 3


def test_large_basket_reads_are_bounded_and_incomplete_responses_are_rejected() -> None:
    ids = [str(index + 1) for index in range(405)]
    handler, captured = _rpc(dict.fromkeys(ids, 2))

    async def run() -> None:
        client = await make_deposit_client()
        install_rpc_handler(client, handler)
        try:
            assert await read_directional_position_balances(client._ctx, ids) == [2] * 405
            assert len(captured) == 3

            def incomplete(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content)
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": "0x" + abi_encode(["uint256[]"], [[2]]).hex(),
                    },
                    request=request,
                )

            install_rpc_handler(client, incomplete)
            with pytest.raises(UnexpectedResponseError, match="one balance per position"):
                await read_directional_position_balances(client._ctx, ids[:2])
        finally:
            await client.close()

    asyncio.run(run())

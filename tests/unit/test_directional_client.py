# pyright: reportPrivateUsage=false
import asyncio
from collections.abc import Callable
from typing import cast

import httpx
import pytest
from _relayer_helpers import (
    install_relayer_handler,
    install_rpc_handler,
    install_sync_relayer_handler,
    make_deposit_client,
    make_sync_deposit_client,
    request_json,
)
from eth_abi.abi import encode as abi_encode
from eth_utils.crypto import keccak

from polymarket._internal.environment import PRODUCTION_CONFIG
from polymarket.models.types import PositionId

_EVENT = bytes.fromhex("0400112233445566778899aabbccddeeff000400000000000000000102")
_LINE_ONE_CONDITION = _EVENT + b"\x80\x01"
_LINE_THREE_CONDITION = _EVENT + b"\x80\x03"
_ABOVE = PositionId(str(int.from_bytes(_LINE_ONE_CONDITION + b"\x00", "big")))
_BELOW = PositionId(str(int.from_bytes(_LINE_THREE_CONDITION + b"\x01", "big")))


def _relayer_handler(
    signer: str, captured: list[dict[str, object]]
) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/account/transactions/params":
            return httpx.Response(200, json={"address": signer, "nonce": "0"})
        assert request.url.path == "/submit"
        captured.append(cast(dict[str, object], request_json(request)))
        return httpx.Response(
            200,
            json={"state": "STATE_NEW", "transactionID": "tx-directional", "transactionHash": None},
        )

    return handle


def _calls(payload: dict[str, object]) -> list[dict[str, object]]:
    params = cast(dict[str, object], payload["depositWalletParams"])
    return cast(list[dict[str, object]], params["calls"])


def test_sync_splits_directional_condition_without_market_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, object]] = []

    def fail_list_markets(**_kwargs: object) -> None:
        raise AssertionError("Directional conditions must resolve locally")

    with make_sync_deposit_client() as client:
        monkeypatch.setattr(client, "list_markets", fail_list_markets)
        install_sync_relayer_handler(
            client, _relayer_handler(str(client._ctx.signer.address), captured)
        )
        handle = client.split_position(
            condition_id="0x" + _LINE_ONE_CONDITION.hex() + "00",
            amount=1_000_000,
        )
        assert handle.transaction_id == "tx-directional"

    selector = keccak(b"split(bytes31,uint256)")[:4]
    data = abi_encode(["bytes31", "uint256"], [_LINE_ONE_CONDITION, 1_000_000])
    assert _calls(captured[0]) == [
        {
            "target": PRODUCTION_CONFIG.protocol_v2_router,
            "value": "0",
            "data": "0x" + (selector + data).hex(),
        }
    ]


def test_async_merges_reversed_directional_pair_using_fresh_max() -> None:
    captured: list[dict[str, object]] = []

    def rpc(request: httpx.Request) -> httpx.Response:
        body = cast(dict[str, object], request_json(request))
        assert body["method"] == "eth_call"
        result = "0x" + abi_encode(["uint256[]"], [[2_000_000, 1_000_000]]).hex()
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    async def run() -> None:
        async with await make_deposit_client() as client:
            install_relayer_handler(
                client, _relayer_handler(str(client._ctx.signer.address), captured)
            )
            install_rpc_handler(client, rpc)
            handle = await client.merge_directional(_BELOW, _ABOVE)
            assert handle.transaction_id == "tx-directional"

    asyncio.run(run())
    selector = keccak(b"mergeDirectional(bytes29,uint256,uint256,uint256)")[:4]
    data = abi_encode(["bytes29", "uint256", "uint256", "uint256"], [_EVENT, 1, 3, 1_000_000])
    assert _calls(captured[0]) == [
        {
            "target": PRODUCTION_CONFIG.protocol_v2_router,
            "value": "0",
            "data": "0x" + (selector + data).hex(),
        }
    ]

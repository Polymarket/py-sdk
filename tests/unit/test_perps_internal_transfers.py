"""Internal transfer history parsing and pagination boundaries."""

import asyncio
from typing import Any

import httpx
import pytest

from polymarket._internal.actions.perps.account import list_internal_transfers
from polymarket._internal.actions.perps.paging import (
    encode_perps_cursor,
)
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import (
    UserInputError,
)

_RECIPIENT = "0x9965507D1a55bcC2695C58ba16FB37d819B0A4dc"


def test_activity_history_uses_server_cursor_and_native_atoms() -> None:
    from polymarket._internal.actions.perps.account import list_internal_transfers

    seen: list[dict[str, str]] = []

    def page(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/account/activity"
        seen.append(dict(request.url.params))
        first = len(seen) == 1
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "kind": "transfers",
                        "event_id": str(2**64 - len(seen)),
                        "timestamp_ns": "1000000001",
                        "direction": "incoming",
                        "amount_atoms": "18446744073709551616",
                        "asset_id": 3,
                        "type": None,
                        "asset": None,
                        "amount": None,
                        "counterparty": None,
                    }
                ],
                "more": first,
                **({"cursor": "server-token"} if first else {}),
            },
        )

    async def run() -> None:
        async with httpx.AsyncClient(
            base_url="https://perps.test", transport=httpx.MockTransport(page)
        ) as http:
            api = AsyncTransport(base_url="https://perps.test", client=http)
            first = await list_internal_transfers(api, start=100, end=1001).first_page()
            assert first.next_cursor and first.next_cursor != "server-token"
            second = await list_internal_transfers(api, cursor=first.next_cursor).first_page()
            assert not second.has_more
            row = first.items[0]
            assert row.transfer_id == 2**64 - 1 and row.amount_atoms == 2**64 and row.amount is None
            assert seen[1] == {**seen[0], "cursor": "server-token"}

    asyncio.run(run())


@pytest.mark.parametrize(
    "state",
    [
        {"kind": "perpsWithdrawals", "start_timestamp": 0, "end_timestamp": 1, "seen_keys": []},
        {
            "kind": "perpsInternalTransfers",
            "start_timestamp": True,
            "end_timestamp": 1,
            "seen_keys": [],
        },
        {
            "kind": "perpsInternalTransfers",
            "start_timestamp": 0,
            "end_timestamp": 1,
            "seen_keys": [1],
        },
        {
            "kind": "perpsInternalTransfers",
            "start_timestamp": 0,
            "end_timestamp": -1,
            "seen_keys": [],
        },
    ],
)
def test_history_rejects_invalid_cursor_before_transport(state: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("invalid cursor reached transport")

    async def run() -> None:
        async with httpx.AsyncClient(
            base_url="https://perps.test", transport=httpx.MockTransport(handler)
        ) as client:
            transport = AsyncTransport(base_url="https://perps.test", client=client)
            for cursor in (encode_perps_cursor(state), "not-base64"):
                with pytest.raises(UserInputError):
                    await list_internal_transfers(transport, cursor=cursor).first_page()

    asyncio.run(run())

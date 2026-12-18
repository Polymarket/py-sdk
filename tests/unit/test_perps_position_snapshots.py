# pyright: reportPrivateUsage=false
import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, assert_type

import httpx
import pytest

from polymarket import ApiKeyCreds, AsyncPublicClient, AsyncSecureClient
from polymarket._internal.actions.perps.position_snapshots import (
    build_position_snapshot_selection,
)
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import UnexpectedResponseError, UserInputError
from polymarket.models.perps.position_snapshots import (
    PerpsPositionSnapshotFill,
    PerpsPositionSnapshots,
)


def test_snapshot_precision_order_and_discriminator() -> None:
    snapshot = dict(
        position_cycle_id="opaque:cycle",
        side="long",
        started_at=0,
        as_of_at=1234,
        is_closed=True,
        size_after="0",
        entry_price="100.000000000000000001",
        as_of_price="120",
        pnl="20.000000000000000001",
        pnl_percent=None,
        leverage=None,
        chart={"candles": [], "markers": []},
    )
    statuses = [
        "not_found",
        "history_pending",
        "history_limit",
        "resource_limit",
        "temporarily_unavailable",
        "unavailable",
    ]
    response = PerpsPositionSnapshots.parse_response(
        dict(
            history_as_of_at=1234,
            active=[dict(instrument_id=i, status=status) for i, status in enumerate(statuses)],
            history=[
                dict(
                    instrument_id=7, trade_id="18446744073709551615", status="ok", snapshot=snapshot
                )
            ],
        )
    )
    assert [item.status for item in response.active] == statuses
    selected = response.history[0]
    assert selected.status == "ok"
    assert selected.snapshot.pnl == Decimal("20.000000000000000001")
    assert selected.snapshot.started_at == datetime(1970, 1, 1, tzinfo=UTC)
    assert selected.trade_id == "18446744073709551615"
    assert selected.snapshot.leverage is None
    for item in [
        dict(instrument_id=7, trade_id="1", status="ok"),
        dict(instrument_id=7, trade_id="1", status="not_found", snapshot=snapshot),
        dict(instrument_id=7, trade_id="01", status="ok", snapshot=snapshot),
    ]:
        with pytest.raises(UnexpectedResponseError):
            PerpsPositionSnapshots.parse_response(
                dict(history_as_of_at=0, active=[], history=[item])
            )


def test_selection_bounds_and_numeric_duplicate_identity() -> None:
    first = PerpsPositionSnapshotFill(instrument_id=7, trade_id="1", timestamp=0)
    duplicate = PerpsPositionSnapshotFill(instrument_id=7, trade_id="01", timestamp=1)
    with pytest.raises(UserInputError):
        build_position_snapshot_selection(history_fills=(first, duplicate))
    with pytest.raises(UserInputError):
        build_position_snapshot_selection()
    with pytest.raises(UserInputError):
        build_position_snapshot_selection(active_instrument_ids=(1, 1))
    with pytest.raises(UserInputError):
        build_position_snapshot_selection(active_instrument_ids=tuple(range(21)))
    assert build_position_snapshot_selection(
        active_instrument_ids=(4294967295, 0), history_fills=(first,)
    ) == {
        "active_instrument_ids": [4294967295, 0],
        "history_fills": [{"instrument_id": 7, "trade_id": "1", "timestamp": 0}],
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"active_instrument_ids": None},
        {"history_fills": None},
        {"active_instrument_ids": [True]},
        {"active_instrument_ids": [4294967296]},
        {
            "history_fills": [
                PerpsPositionSnapshotFill(
                    instrument_id=1, trade_id="18446744073709551616", timestamp=0
                )
            ]
        },
        {"history_fills": [PerpsPositionSnapshotFill(instrument_id=1, trade_id="+1", timestamp=0)]},
        {
            "history_fills": [
                PerpsPositionSnapshotFill(instrument_id=1, trade_id="1", timestamp=18446744073710)
            ]
        },
        {
            "history_fills": [
                PerpsPositionSnapshotFill(
                    instrument_id=1, trade_id="1", timestamp=datetime(2026, 1, 1)
                )
            ]
        },
    ],
)
def test_invalid_selection(kwargs: dict[str, Any]) -> None:
    with pytest.raises(UserInputError):
        build_position_snapshot_selection(**kwargs)


async def _test_public_client_request_is_anonymous_and_preserves_order(secure: bool) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        assert "POLYMARKET-PROXY" not in request.headers
        assert "POLYMARKET-SECRET" not in request.headers
        assert request.method == "POST"
        assert request.url.path == "/v1/info/position-snapshots"
        assert json.loads(request.content) == {
            "address": "0x1111111111111111111111111111111111111111",
            "active_instrument_ids": [9, 0],
            "history_fills": [
                {
                    "instrument_id": 7,
                    "trade_id": "18446744073709551615",
                    "timestamp": 18446744073709,
                }
            ],
        }
        return httpx.Response(200, json={"active": [], "history": [], "history_as_of_at": 0})

    client = (
        await AsyncSecureClient._create(
            private_key="0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80",
            wallet="0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266",
            credentials=ApiKeyCreds(
                key="test-key", passphrase="test-passphrase", secret="dGVzdA=="
            ),
            validate_credentials=False,
        )
        if secure
        else AsyncPublicClient()
    )
    async with (
        httpx.AsyncClient(
            base_url="https://perps.test", transport=httpx.MockTransport(handler)
        ) as http,
        client,
    ):
        await client._ctx.perps.close()
        transport = AsyncTransport(base_url="https://perps.test", client=http)
        if isinstance(client, AsyncSecureClient):
            client._ctx = replace(client._ctx, perps=transport)
        else:
            client._ctx = replace(client._ctx, perps=transport)
        snapshots = await client.fetch_perps_position_snapshots(
            address="0x1111111111111111111111111111111111111111",
            active_instrument_ids=(9, 0),
            history_fills=(
                PerpsPositionSnapshotFill(
                    instrument_id=7, trade_id="18446744073709551615", timestamp=18446744073709
                ),
            ),
        )
        assert isinstance(snapshots, PerpsPositionSnapshots)
        assert_type(snapshots, PerpsPositionSnapshots)
        assert snapshots.active == () and snapshots.history == ()
    assert len(captured) == 1


@pytest.mark.parametrize("secure", [False, True])
def test_public_client_request_is_anonymous_and_preserves_order(secure: bool) -> None:
    asyncio.run(_test_public_client_request_is_anonymous_and_preserves_order(secure))


def test_session_reads_snapshot_for_its_wallet(monkeypatch: pytest.MonkeyPatch) -> None:
    from eth_account import Account
    from perps_retail_fixture import vector_key

    from polymarket.perps import PerpsSession

    async def run() -> None:
        owner = Account.create()
        session = PerpsSession(
            chain_id=137,
            credential=vector_key(),
            owner_signer=owner,
            rest_url="https://perps.test",
            account_ws_url="ws://localhost",
            order_ws_url="ws://localhost",
        )

        async def response(path: str, *, json: dict[str, Any]) -> dict[str, Any]:
            assert path == "/v1/info/position-snapshots"
            assert json == {
                "address": owner.address,
                "active_instrument_ids": [7],
                "history_fills": [],
            }
            return {"active": [], "history": [], "history_as_of_at": 0}

        monkeypatch.setattr(session._api, "post_json", response)
        async with session:
            await session.fetch_position_snapshots(active_instrument_ids=[7])

    asyncio.run(run())

# pyright: reportPrivateUsage=false
"""Retail HTTP strategy and account control contracts."""

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from perps_retail_fixture import vector_key

from polymarket._internal.actions.perps import retail_strategies as retail
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import UnexpectedResponseError, UserInputError
from polymarket.models.perps.market import PerpsInstrument
from polymarket.models.perps.requests import PerpsPositionTpSlTrigger, PerpsPositionTrailingStop
from polymarket.perps import PerpsSession


def test_native_strategy_units_preserve_precision() -> None:
    assert retail.units("123.45", 2, 2**64 - 1) == "12345"
    assert retail.units("18446744073709551615", 0, 2**64 - 1) == str(2**64 - 1)
    for bad in ("1.234", "18446744073709551616", "NaN"):
        with pytest.raises(UserInputError):
            retail.units(bad, 2, 2**64 - 1)
    with pytest.raises(UnexpectedResponseError):
        retail.receipt({"ok": True, "wal_sequence": "-1"})


def test_strategy_ids_and_controls_use_signed_http(monkeypatch: pytest.MonkeyPatch) -> None:
    key = vector_key()
    market = PerpsInstrument.model_construct(price_decimals=2, quantity_decimals=3)
    monkeypatch.setattr(retail, "instrument", AsyncMock(return_value=market))
    calls: list[tuple[str, dict[str, Any]]] = []
    parent = 2**64 - 1
    client_id = "ab" * 16

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"].startswith("Matchbox-Session 7:")
        path = request.url.path
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        calls.append((path, body))
        committed = {"ok": True, "wal_sequence": "123"}
        if path == "/v1/account/parents":
            return httpx.Response(
                200, json=[{"parent_id": str(parent), "market": 7, "side": "buy"}]
            )
        if path == "/v1/orders/twap":
            if "total_lots" in body:
                assert body["client_order_id"] == client_id and body["total_lots"] == "12345"
                assert body["duration_ns"] == "300000000000"
                return httpx.Response(200, json={**committed, "order_id": str(parent)})
            assert body["target_parent_id"] == str(parent)
        if path == "/v1/trade/chases" and request.method == "POST":
            assert body["coid"] == client_id
            return httpx.Response(
                200, json={**committed, "parent_id": str(parent), "ts": 1700000000000}
            )
        if path == "/v1/orders/batch":
            take, stop = body["items"]
            assert take["trigger_price_ticks"] == "12345" and take["quantity_lots"] == "1000"
            assert stop["trail_bps"] == 100 and stop["quantity_lots"] == "0"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "index": i,
                            "terminal": {"status": "accepted", "order_id": str(parent - i)},
                        }
                        for i in (0, 1)
                    ]
                },
            )
        return httpx.Response(200, json=committed)

    async def run() -> None:
        async with (
            httpx.AsyncClient(
                base_url="https://perps.test",
                transport=httpx.MockTransport(handler),
                event_hooks={"request": [key.sign_request]},
            ) as http,
            PerpsSession(
                chain_id=137,
                credential=key,
                rest_url="https://perps.test",
                account_ws_url="ws://localhost",
                order_ws_url="ws://localhost",
            ) as session,
        ):
            await session._api.close()
            session._api = AsyncTransport(base_url="https://perps.test", client=http)
            twap = await session.create_twap(
                instrument_id=7,
                side="BUY",
                quantity="12.345",
                duration_ms=300000,
                client_order_id=client_id,
            )
            assert twap.twap_id == parent and twap.timestamp is None
            await session.pause_twap(twap_id=twap.twap_id)
            await session.resume_twap(twap_id=twap.twap_id)
            await session.cancel_twap(twap_id=twap.twap_id)
            chase = await session.create_chase(
                instrument_id=7, side="BUY", quantity="1", client_order_id=client_id
            )
            assert chase.chase_id == parent and chase.timestamp is not None
            await session.cancel_chase(chase_id=chase.chase_id)
            await session.disarm_auto_cancel()
            assert calls[-1] == ("/v2/account/lease", {"mode": "absolute", "time": 0})
            placed = await retail.trailing_protection(
                session._api,
                7,
                False,
                PerpsPositionTpSlTrigger(trigger_price="123.45", quantity="1"),
                PerpsPositionTrailingStop(trailing_bps=100),
                None,
            )
            assert placed.take_profit and placed.take_profit.order_id == parent
            assert placed.stop_loss and placed.stop_loss.order_id == parent - 1

    asyncio.run(run())

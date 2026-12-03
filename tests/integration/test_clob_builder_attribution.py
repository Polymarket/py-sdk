import contextlib
from decimal import Decimal

import httpx
import pytest

from polymarket import AsyncSecureClient, BuilderApiKey, Environment, Market
from polymarket.models.clob.order_response import AcceptedOrder

pytestmark = pytest.mark.anyio


def _yes_token_id(market: Market) -> str:
    token_id = market.outcomes.yes.token_id
    assert token_id is not None
    return token_id


def _minimum_order_size(market: Market) -> Decimal:
    size = market.trading.minimum_order_size
    assert size is not None
    return size


def _minimum_tick_size(market: Market) -> Decimal:
    tick_size = market.trading.minimum_tick_size
    assert tick_size is not None
    return tick_size


@pytest.mark.integration
@pytest.mark.metered
async def test_get_builder_fee_rates_against_live_clob(
    builder_code: str,
    deposit_wallet_client: AsyncSecureClient,
) -> None:
    rates = await deposit_wallet_client.get_builder_fee_rates(builder_code)
    maker, taker = rates.maker, rates.taker
    assert maker >= Decimal(0)
    assert taker >= Decimal(0)
    assert maker < Decimal(1)
    assert taker < Decimal(1)


@pytest.mark.integration
@pytest.mark.metered
async def test_place_limit_order_with_builder_code_round_trips(
    builder_code: str,
    deposit_wallet_client: AsyncSecureClient,
    tradable_market: Market,
) -> None:
    token_id = _yes_token_id(tradable_market)
    price = _minimum_tick_size(tradable_market)
    size = _minimum_order_size(tradable_market)

    placed_id: str | None = None
    try:
        placed = await deposit_wallet_client.place_limit_order(
            token_id=token_id,
            price=price,
            size=size,
            side="BUY",
            builder_code=builder_code,
        )
        assert isinstance(placed, AcceptedOrder)
        placed_id = placed.order_id
    finally:
        if placed_id is not None:
            with contextlib.suppress(Exception):
                await deposit_wallet_client.cancel_order(order_id=placed_id)


@pytest.mark.integration
@pytest.mark.metered
async def test_builder_key_signs_an_order_placed_and_cancelled_on_the_session(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    builder_api_key: BuilderApiKey,
    integration_environment: Environment,
    tradable_market: Market,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Live side effects: places one post-only BUY at the market's minimum price
    # and size, which rests without filling, then cancels it.
    order_requests: list[httpx.Request] = []
    send = httpx.AsyncClient.send

    async def observe(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        if request.url.path == "/v1/orders":
            order_requests.append(request)
        return await send(self, request, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx.AsyncClient, "send", observe)
    client = await AsyncSecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        api_key=builder_api_key,
        environment=integration_environment,
    )
    try:
        placed = await client.place_limit_order(
            token_id=_yes_token_id(tradable_market),
            price=_minimum_tick_size(tradable_market),
            size=_minimum_order_size(tradable_market),
            side="BUY",
            post_only=True,
        )
        assert isinstance(placed, AcceptedOrder)
        order_id = str(placed.order_id)
        cancellation = await client.cancel_order(order_id=order_id)
        assert order_id in cancellation.canceled
    finally:
        with contextlib.suppress(Exception):
            await client.end_authentication()

    assert [request.method for request in order_requests] == ["POST", "DELETE"]
    for request in order_requests:
        # The session authorizes the order; the Builder key signs it.
        assert request.headers["Authorization"].startswith("Bearer ")
        assert request.headers.get("POLY_BUILDER_API_KEY") == builder_api_key.key
        assert request.headers.get("POLY_BUILDER_SIGNATURE")
        assert "X-API-Key" not in request.headers

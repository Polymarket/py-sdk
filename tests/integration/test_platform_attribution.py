# pyright: reportPrivateUsage=false
"""Application attribution with a Platform API Key against the live service.

Side effects: the session tests open sessions for the Deposit Wallet signer, and
the browser sign-in and bind tests open one for a freshly generated account; all
are revoked. The order test places one post-only order and cancels it. The
challenge test only requests a sign-in challenge. The migration tests exchange
the signer's API credentials, which are never revoked, for sessions that are.
The public-client test only reads.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

import httpx
import pytest
from _api_credentials import obtain_api_credentials
from eth_account import Account

from polymarket import (
    AcceptedOrder,
    AsyncPublicClient,
    AsyncSecureClient,
    Environment,
    Market,
    PlatformApiKey,
    PublicClient,
    SecureClient,
)
from polymarket._internal.actions import identity
from polymarket._internal.actions.identity import parse_access_token_claims
from polymarket._internal.environment import get_environment_config
from polymarket.clients._transport import SyncTransport
from polymarket.streams import UserEvent, UserOrderEvent, UserSpec


@dataclass(frozen=True)
class _Sent:
    method: str
    path: str
    platform_key: str | None
    builder_key: str | None
    bearer: bool


@pytest.fixture
def sent_requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[_Sent]]:
    """Observe the requests the SDK sends without changing them."""
    sent: list[_Sent] = []
    send_async = httpx.AsyncClient.send
    send_sync = httpx.Client.send

    def record(request: httpx.Request) -> None:
        sent.append(
            _Sent(
                method=request.method,
                path=request.url.path,
                platform_key=request.headers.get("X-API-Key"),
                builder_key=request.headers.get("POLY_BUILDER_API_KEY"),
                bearer=request.headers.get("Authorization", "").startswith("Bearer "),
            )
        )

    async def observe_async(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        record(request)
        return await send_async(self, request, **kwargs)  # type: ignore[arg-type]

    def observe_sync(
        self: httpx.Client, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        record(request)
        return send_sync(self, request, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx.AsyncClient, "send", observe_async)
    monkeypatch.setattr(httpx.Client, "send", observe_sync)
    yield sent


def _key_for(sent_requests: list[_Sent], path: str) -> set[str | None]:
    return {sent.platform_key for sent in sent_requests if sent.path == path}


def _assert_account_requests_carry_only_the_session(sent_requests: list[_Sent], path: str) -> None:
    requests = [sent for sent in sent_requests if sent.path == path]
    assert requests
    assert all(
        sent.platform_key is None and sent.builder_key is None and sent.bearer for sent in requests
    )


@pytest.mark.integration
def test_public_clients_send_the_platform_key_on_every_request(
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
    sent_requests: list[_Sent],
) -> None:
    async def read_async() -> None:
        async with AsyncPublicClient(
            environment=integration_environment, platform_api_key=platform_api_key
        ) as client:
            await client.list_tags(page_size=1).first_page()
            await client.list_markets(page_size=1).first_page()

    with PublicClient(
        environment=integration_environment, platform_api_key=platform_api_key
    ) as client:
        client.list_tags(page_size=1).first_page()
        client.list_markets(page_size=1).first_page()
    asyncio.run(read_async())

    assert len(sent_requests) >= 4
    # A public client has no session, so the key attributes each request.
    assert all(
        sent.platform_key == platform_api_key.key and not sent.bearer for sent in sent_requests
    )


@pytest.mark.integration
@pytest.mark.metered
def test_platform_key_attributes_the_session_and_is_sent_only_to_establish_it(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
    sent_requests: list[_Sent],
) -> None:
    async def run() -> str | None:
        client = await AsyncSecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            platform_api_key=platform_api_key,
            environment=integration_environment,
        )
        claims = parse_access_token_claims(client.credentials.access_token)
        await client.list_open_orders().first_page()
        await client._refresh_credentials()
        async with await client.end_authentication() as public:
            await public.list_tags(page_size=1).first_page()
        return claims.client_id

    client_id = asyncio.run(run())

    def key_for(path: str) -> set[str | None]:
        return {sent.platform_key for sent in sent_requests if sent.path == path}

    assert key_for("/v1/auth/challenge") == {platform_api_key.key}
    assert key_for("/v1/auth/login") == {platform_api_key.key}
    assert key_for("/v1/auth/refresh") == {None}
    assert key_for("/v1/auth/logout") == {None}
    orders = [sent for sent in sent_requests if sent.path == "/v1/me/orders"]
    assert orders
    # Account requests carry only the session: no key and no builder signing.
    assert all(
        sent.platform_key is None and sent.builder_key is None and sent.bearer for sent in orders
    )
    # The client returned after the session ends keeps attributing requests.
    assert key_for("/v1/tags") == {platform_api_key.key}
    # The session is bound to the application identity of the key.
    assert isinstance(client_id, str)


@pytest.mark.integration
def test_platform_challenge_is_an_ownership_attestation_for_the_signer(
    deposit_wallet_private_key: str,
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
) -> None:
    signer = Account.from_key(deposit_wallet_private_key).address

    with PublicClient(
        environment=integration_environment, platform_api_key=platform_api_key
    ) as client:
        challenge = client.create_ownership_challenge(signer_address=signer)

    typed_data = challenge["typedData"]
    assert typed_data["primaryType"] == "ClobAuth"
    assert typed_data["message"]["address"].lower() == signer.lower()


@pytest.mark.integration
@pytest.mark.metered
def test_a_challenge_served_with_the_key_signs_in_a_client_without_it(
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
) -> None:
    # A fresh account keeps this sign-in independent of other sessions for the test wallet.
    signer = identity.signer_from_private_key(Account.create().key.hex())
    with PublicClient(
        environment=integration_environment, platform_api_key=platform_api_key
    ) as backend:
        served = backend.create_ownership_challenge(
            signer_address=signer.address, wallet=signer.address
        )

    # The untrusted client signs the served challenge and signs in without the key.
    config = get_environment_config(integration_environment)
    challenge = identity.parse_ownership_challenge(served)
    signature = identity.sign_ownership_challenge(signer, challenge, chain_id=config.chain_id)
    untrusted = SyncTransport(base_url=config.predictions_url)
    try:
        issued = identity.parse_issued_tokens(
            untrusted.post_json(
                identity.LOGIN_PATH,
                json=identity.build_login_request(
                    challenge_id=challenge.challenge_id, signature=signature
                ),
            )
        )
        try:
            assert identity.issued_for(issued, signer=signer.address, wallet=signer.address)
            assert parse_access_token_claims(issued.access_token).client_id is not None
        finally:
            identity.revoke_session_sync(untrusted, issued.access_token)
    finally:
        untrusted.close()


@pytest.mark.integration
@pytest.mark.metered
def test_sync_platform_key_attributes_the_session_and_is_sent_only_to_establish_it(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
    sent_requests: list[_Sent],
) -> None:
    client = SecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        platform_api_key=platform_api_key,
        environment=integration_environment,
    )
    claims = parse_access_token_claims(client.credentials.access_token)
    client.list_open_orders().first_page()
    client._refresh_credentials()
    with client.end_authentication() as public:
        public.list_tags(page_size=1).first_page()

    assert _key_for(sent_requests, "/v1/auth/challenge") == {platform_api_key.key}
    assert _key_for(sent_requests, "/v1/auth/login") == {platform_api_key.key}
    assert _key_for(sent_requests, "/v1/auth/refresh") == {None}
    assert _key_for(sent_requests, "/v1/auth/logout") == {None}
    _assert_account_requests_carry_only_the_session(sent_requests, "/v1/me/orders")
    assert _key_for(sent_requests, "/v1/tags") == {platform_api_key.key}
    assert isinstance(claims.client_id, str)


@pytest.mark.integration
@pytest.mark.metered
def test_sync_platform_key_binds_a_wallet_and_keeps_the_application(
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
    sent_requests: list[_Sent],
) -> None:
    # A fresh account keeps this bind independent of the test wallet's sessions.
    account = Account.create()
    onboarding = SecureClient.create(
        private_key=account.key.hex(),
        platform_api_key=platform_api_key,
        environment=integration_environment,
        wallet_setup=False,
    )
    client = onboarding
    try:
        before = parse_access_token_claims(onboarding.credentials.access_token)
        assert before.wallet is None
        assert isinstance(before.client_id, str)

        client = onboarding.upgrade_credentials(wallet=account.address)
        after = parse_access_token_claims(client.credentials.access_token)
        assert after.wallet == account.address
        # The bound session stays attributed to the application.
        assert after.client_id == before.client_id
        client.list_open_orders().first_page()
    finally:
        client.end_authentication()

    # Binding is part of establishing the session, so it carries the key.
    assert _key_for(sent_requests, identity.BIND_PATH) == {platform_api_key.key}
    _assert_account_requests_carry_only_the_session(sent_requests, "/v1/me/orders")


@pytest.mark.integration
@pytest.mark.metered
def test_platform_key_migrates_saved_api_credentials_and_attributes_the_session(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
    sent_requests: list[_Sent],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = obtain_api_credentials(
        integration_environment, identity.signer_from_private_key(deposit_wallet_private_key)
    )

    def refuse_to_sign(*_: object, **__: object) -> str:
        raise AssertionError("migration must not ask the wallet to sign")

    monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)
    client = SecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        credentials=saved,
        platform_api_key=platform_api_key,
        environment=integration_environment,
    )
    try:
        claims = parse_access_token_claims(client.credentials.access_token)
        client.list_open_orders().first_page()
    finally:
        client.end_authentication()

    # Migration needs no challenge, and the key is sent only to establish the session.
    assert _key_for(sent_requests, "/v1/auth/challenge") == set()
    assert _key_for(sent_requests, identity.MIGRATE_PATH) == {platform_api_key.key}
    _assert_account_requests_carry_only_the_session(sent_requests, "/v1/me/orders")
    assert isinstance(claims.client_id, str)


@pytest.mark.integration
@pytest.mark.metered
def test_platform_key_migrates_saved_api_credentials_without_a_wallet_then_binds_it(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signer = identity.signer_from_private_key(deposit_wallet_private_key)
    saved = obtain_api_credentials(integration_environment, signer)

    def refuse_to_sign(*_: object, **__: object) -> str:
        raise AssertionError("migrating and binding must not ask the wallet to sign")

    monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)
    with PublicClient(
        environment=integration_environment, platform_api_key=platform_api_key
    ) as backend:
        migrated = backend.migrate_credentials(credentials=saved, signer_address=signer.address)
    application = parse_access_token_claims(migrated.access_token).client_id
    assert isinstance(application, str)

    onboarding = SecureClient.create(
        private_key=deposit_wallet_private_key,
        credentials=migrated,
        environment=integration_environment,
        wallet_setup=False,
    )
    client = onboarding
    try:
        assert parse_access_token_claims(onboarding.credentials.access_token).wallet is None

        client = onboarding.upgrade_credentials(wallet=deposit_wallet_address)
        claims = parse_access_token_claims(client.credentials.access_token)
        assert claims.wallet is not None
        assert claims.wallet.lower() == deposit_wallet_address.lower()
        # The bound session stays attributed to the application.
        assert claims.client_id == application
        client.list_open_orders().first_page()
    finally:
        client.end_authentication()


@pytest.mark.integration
@pytest.mark.metered
def test_platform_key_session_places_an_order_and_streams_its_events(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
    tradable_market: Market,
    sent_requests: list[_Sent],
) -> None:
    # Live side effects: places one post-only order at the minimum price and cancels it.
    token_id = tradable_market.outcomes.yes.token_id
    price = tradable_market.trading.minimum_tick_size
    size = tradable_market.trading.minimum_order_size
    assert token_id is not None
    assert price is not None
    assert size is not None

    async def next_order_event(events: AsyncIterator[UserEvent], order_id: str) -> UserOrderEvent:
        async for event in events:
            if isinstance(event, UserOrderEvent) and event.payload.id == order_id:
                return event
        raise AssertionError("the user stream ended before the order event arrived")

    async def run() -> UserOrderEvent:
        client = await AsyncSecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            platform_api_key=platform_api_key,
            environment=integration_environment,
        )
        try:
            async with await client.subscribe(UserSpec()) as events:
                # Give the subscription time to start before the order exists.
                await asyncio.sleep(1)
                placed = await client.place_limit_order(
                    token_id=str(token_id), price=price, size=size, side="BUY", post_only=True
                )
                assert isinstance(placed, AcceptedOrder)
                order_id = str(placed.order_id)
                try:
                    return await asyncio.wait_for(next_order_event(events, order_id), timeout=30)
                finally:
                    cancellation = await client.cancel_order(order_id=order_id)
                    assert order_id in cancellation.canceled
        finally:
            with contextlib.suppress(Exception):
                await client.end_authentication()

    event = asyncio.run(run())

    assert event.payload.asset_id == token_id
    # Orders carry only the session: no key and no builder signing.
    _assert_account_requests_carry_only_the_session(sent_requests, "/v1/orders")

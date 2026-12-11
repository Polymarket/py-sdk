import base64
import json
from collections.abc import Iterator

import httpx
import pytest

from polymarket import (
    AsyncSecureClient,
    BuilderApiKey,
    Environment,
    PlatformApiKey,
    RelayerApiKey,  # pyright: ignore[reportDeprecated]
    SecureClient,
)
from polymarket._internal.environment import PRODUCTION_CONFIG, get_environment_config

pytestmark = pytest.mark.anyio

_SUBMISSION_PATH = "/v1/wallets/transactions"


@pytest.fixture
def submissions(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """Observe the gasless submissions the SDK sends without changing them."""
    sent: list[httpx.Request] = []
    send = httpx.AsyncClient.send

    async def observe(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        if request.method == "POST" and request.url.path == _SUBMISSION_PATH:
            sent.append(request)
        return await send(self, request, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx.AsyncClient, "send", observe)
    yield sent


def _submission_key_headers(request: httpx.Request) -> list[str]:
    return [
        name
        for name in request.headers
        if name.lower().startswith(("poly_builder_", "relayer_api_key"))
    ]


def _builder_code_of(request: httpx.Request) -> object:
    """Read the builder code claim of the session token the request carries."""
    token = request.headers["Authorization"].removeprefix("Bearer ")
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return claims.get("builder_code")


async def _transfer_ten_units_to_signer(
    client: AsyncSecureClient, environment: Environment
) -> None:
    handle = await client.transfer_erc20(
        token_address=get_environment_config(environment).collateral_token,
        recipient_address=client.signer,
        amount=10,
        metadata="Test gasless transfer on the session alone",
    )
    await handle.wait()


@pytest.mark.integration
@pytest.mark.metered
async def test_deposit_wallet_transfers_with_only_the_session(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
    submissions: list[httpx.Request],
) -> None:
    # Live side effect: transfers 10 base units of collateral from the Deposit Wallet to its signer.
    client = await AsyncSecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        environment=integration_environment,
    )
    async with client:
        await _transfer_ten_units_to_signer(client, integration_environment)

    assert len(submissions) == 1
    request = submissions[0]
    assert request.headers.get("Authorization", "").startswith("Bearer ")
    assert "X-API-Key" not in request.headers
    assert _submission_key_headers(request) == []
    assert _builder_code_of(request) is None


@pytest.mark.integration
@pytest.mark.metered
async def test_deposit_wallet_transfers_under_a_platform_key_without_a_submission_key(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    platform_api_key: PlatformApiKey,
    integration_environment: Environment,
    submissions: list[httpx.Request],
) -> None:
    # Live side effect: transfers 10 base units of collateral from the Deposit Wallet to its signer.
    client = await AsyncSecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        platform_api_key=platform_api_key,
        environment=integration_environment,
    )
    async with client:
        await _transfer_ten_units_to_signer(client, integration_environment)

    assert len(submissions) == 1
    request = submissions[0]
    assert request.headers.get("Authorization", "").startswith("Bearer ")
    assert "X-API-Key" not in request.headers
    assert _submission_key_headers(request) == []
    assert isinstance(_builder_code_of(request), str)


@pytest.mark.integration
@pytest.mark.metered
async def test_deposit_wallet_transfers_signed_by_a_builder_key(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    builder_api_key: BuilderApiKey,
    integration_environment: Environment,
    submissions: list[httpx.Request],
) -> None:
    # Live side effect: transfers 10 base units of collateral from the Deposit Wallet to its signer.
    client = await AsyncSecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        api_key=builder_api_key,
        environment=integration_environment,
    )
    async with client:
        await _transfer_ten_units_to_signer(client, integration_environment)

    assert len(submissions) == 1
    request = submissions[0]
    assert request.headers.get("Authorization", "").startswith("Bearer ")
    assert request.headers.get("POLY_BUILDER_API_KEY") == builder_api_key.key
    assert request.headers.get("POLY_BUILDER_SIGNATURE")
    assert not any(name.lower().startswith("relayer_api_key") for name in request.headers)
    assert _builder_code_of(request) is None


@pytest.mark.integration
@pytest.mark.metered
async def test_deposit_wallet_transfers_with_a_deprecated_relayer_key_configured(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    relayer_api_key: RelayerApiKey,  # pyright: ignore[reportDeprecated]
    integration_environment: Environment,
    submissions: list[httpx.Request],
) -> None:
    # Live side effect: transfers 10 base units of collateral from the Deposit Wallet to its signer.
    client = await AsyncSecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        api_key=relayer_api_key,
        environment=integration_environment,
    )
    async with client:
        await _transfer_ten_units_to_signer(client, integration_environment)

    assert len(submissions) == 1
    request = submissions[0]
    assert request.headers.get("Authorization", "").startswith("Bearer ")
    assert _submission_key_headers(request) == []
    assert _builder_code_of(request) is None


@pytest.mark.integration
@pytest.mark.metered
async def test_async_secure_client_executes_gasless_transaction_for_proxy_wallet(
    builder_api_key: BuilderApiKey,
    proxy_wallet_private_key: str,
    proxy_wallet_address: str,
) -> None:
    # Live side effect: submits an ERC-20 approval as a representative gasless transaction.
    client = await AsyncSecureClient.create(
        private_key=proxy_wallet_private_key,
        wallet=proxy_wallet_address,
        api_key=builder_api_key,
    )
    async with client:
        assert client.wallet_type == "POLY_PROXY"
        handle = await client.approve_erc20(
            token_address=PRODUCTION_CONFIG.collateral_token,
            spender_address=PRODUCTION_CONFIG.standard_exchange,
            amount=1,
            metadata="Test legacy Proxy wallet gasless execution",
        )
        await handle.wait()


@pytest.mark.integration
@pytest.mark.metered
async def test_async_secure_client_executes_gasless_transaction_for_safe_wallet(
    builder_api_key: BuilderApiKey,
    safe_wallet_private_key: str,
    safe_wallet_address: str,
) -> None:
    # Live side effect: submits an ERC-20 approval as a representative gasless transaction.
    client = await AsyncSecureClient.create(
        private_key=safe_wallet_private_key,
        wallet=safe_wallet_address,
        api_key=builder_api_key,
    )
    async with client:
        assert client.wallet_type == "GNOSIS_SAFE"
        handle = await client.approve_erc20(
            token_address=PRODUCTION_CONFIG.collateral_token,
            spender_address=PRODUCTION_CONFIG.standard_exchange,
            amount=1,
            metadata="Test legacy Safe wallet gasless execution",
        )
        await handle.wait()


@pytest.mark.integration
@pytest.mark.metered
def test_sync_secure_client_executes_gasless_transaction_for_proxy_wallet(
    builder_api_key: BuilderApiKey,
    proxy_wallet_private_key: str,
    proxy_wallet_address: str,
) -> None:
    # Live side effect: submits an ERC-20 approval as a representative gasless transaction.
    with SecureClient.create(
        private_key=proxy_wallet_private_key,
        wallet=proxy_wallet_address,
        api_key=builder_api_key,
    ) as client:
        assert client.wallet_type == "POLY_PROXY"
        handle = client.approve_erc20(
            token_address=PRODUCTION_CONFIG.collateral_token,
            spender_address=PRODUCTION_CONFIG.standard_exchange,
            amount=1,
            metadata="Test legacy Proxy wallet sync gasless execution",
        )
        handle.wait()


@pytest.mark.integration
@pytest.mark.metered
def test_sync_secure_client_executes_gasless_transaction_for_safe_wallet(
    builder_api_key: BuilderApiKey,
    safe_wallet_private_key: str,
    safe_wallet_address: str,
) -> None:
    # Live side effect: submits an ERC-20 approval as a representative gasless transaction.
    with SecureClient.create(
        private_key=safe_wallet_private_key,
        wallet=safe_wallet_address,
        api_key=builder_api_key,
    ) as client:
        assert client.wallet_type == "GNOSIS_SAFE"
        handle = client.approve_erc20(
            token_address=PRODUCTION_CONFIG.collateral_token,
            spender_address=PRODUCTION_CONFIG.standard_exchange,
            amount=1,
            metadata="Test legacy Safe wallet sync gasless execution",
        )
        handle.wait()


@pytest.mark.integration
@pytest.mark.metered
@pytest.mark.parametrize("api_key_fixture", [None, "relayer_api_key"])
@pytest.mark.parametrize(
    ("private_key_fixture", "wallet_fixture", "wallet_type"),
    [
        ("proxy_wallet_private_key", "proxy_wallet_address", "POLY_PROXY"),
        ("safe_wallet_private_key", "safe_wallet_address", "GNOSIS_SAFE"),
    ],
)
async def test_legacy_wallet_executes_gasless_transaction_without_a_builder_key(
    api_key_fixture: str | None,
    private_key_fixture: str,
    wallet_fixture: str,
    wallet_type: str,
    integration_environment: Environment,
    submissions: list[httpx.Request],
    request: pytest.FixtureRequest,
) -> None:
    # Live side effect: submits an ERC-20 approval as a representative gasless transaction.
    api_key = None if api_key_fixture is None else request.getfixturevalue(api_key_fixture)
    client = await AsyncSecureClient.create(
        private_key=request.getfixturevalue(private_key_fixture),
        wallet=request.getfixturevalue(wallet_fixture),
        api_key=api_key,
        environment=integration_environment,
    )
    config = get_environment_config(integration_environment)
    async with client:
        assert client.wallet_type == wallet_type
        handle = await client.approve_erc20(
            token_address=config.collateral_token,
            spender_address=config.standard_exchange,
            amount=1,
            metadata="Test legacy wallet gasless execution without a builder key",
        )
        await handle.wait()

    assert len(submissions) == 1
    submission = submissions[0]
    assert submission.headers.get("Authorization", "").startswith("Bearer ")
    assert "X-API-Key" not in submission.headers
    assert _submission_key_headers(submission) == []

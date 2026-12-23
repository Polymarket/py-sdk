"""Session lifecycle against the live authentication service.

Side effects: each metered test opens its own sessions and revokes them when it
ends. The challenge and rejected sign-in tests open no session.
The migration tests create or derive the signer's API credentials at a
dedicated nonce and exchange them; they are never revoked. The rejected
migration test sends random API credentials and opens no session.
"""

import asyncio
import base64
import contextlib
import secrets
import uuid

import httpx
import pytest
from _api_credentials import obtain_api_credentials
from eth_account import Account

from polymarket import (
    ApiKeyCreds,
    AsyncSecureClient,
    BearerCredentials,
    BuilderApiKey,
    Environment,
    PublicClient,
    RequestRejectedError,
    SecureClient,
    UserInputError,
)
from polymarket._internal.actions import identity
from polymarket._internal.environment import get_environment_config


@pytest.mark.integration
def test_ownership_challenge_needs_no_platform_key(
    integration_environment: Environment,
) -> None:
    signer = Account.create().address

    with PublicClient(environment=integration_environment) as client:
        challenge = client.create_ownership_challenge(signer_address=signer)

    typed_data = challenge["typedData"]
    assert typed_data["primaryType"] == "ClobAuth"
    assert (
        typed_data["domain"]["chainId"] == get_environment_config(integration_environment).chain_id
    )
    assert typed_data["message"]["address"].lower() == signer.lower()


@pytest.mark.integration
def test_sign_in_with_a_wallet_the_signer_cannot_use_is_invalid_input(
    integration_environment: Environment,
) -> None:
    # The challenge rejects the wallet before anything is signed, so no session opens.
    wallet = Account.create().address

    with pytest.raises(UserInputError, match="cannot be used by this signer") as error:
        SecureClient.create(
            environment=integration_environment,
            private_key=Account.create().key.hex(),
            wallet=wallet,
        )

    assert isinstance(error.value.__cause__, RequestRejectedError)
    assert error.value.__cause__.code == "wallet_not_authorized"


@pytest.mark.integration
@pytest.mark.metered
def test_async_restores_a_valid_session_and_reads_without_renewal(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
) -> None:
    async def run() -> tuple[BearerCredentials, list[BearerCredentials], BearerCredentials]:
        initial = await AsyncSecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            environment=integration_environment,
        )
        saved = initial.credentials
        changes: list[BearerCredentials] = []

        # The async client also accepts a coroutine listener.
        async def store(credentials: BearerCredentials) -> None:
            changes.append(credentials)

        restored = await AsyncSecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            credentials=saved,
            environment=integration_environment,
            on_credentials_changed=store,
        )
        try:
            await restored.list_open_orders().first_page()
            return saved, changes, restored.credentials
        finally:
            await asyncio.gather(
                restored.end_authentication(),
                initial.end_authentication(),
                return_exceptions=True,
            )

    saved, changes, current = asyncio.run(run())

    assert changes == []
    assert current == saved


@pytest.mark.integration
@pytest.mark.metered
def test_saved_api_credentials_migrate_without_a_wallet_signature(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = obtain_api_credentials(
        integration_environment, identity.signer_from_private_key(deposit_wallet_private_key)
    )

    def refuse_to_sign(*_: object, **__: object) -> str:
        raise AssertionError("migration must not ask the wallet to sign")

    monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)

    async def run() -> None:
        client = await AsyncSecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            credentials=saved,
            environment=integration_environment,
        )
        try:
            await client.list_open_orders().first_page()
        finally:
            await client.end_authentication()

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.metered
def test_logout_revokes_the_refresh_token(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
) -> None:
    async def run() -> None:
        client = await AsyncSecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            environment=integration_environment,
        )
        saved = client.credentials
        await client.end_authentication()

        config = get_environment_config(integration_environment)
        with httpx.Client(base_url=config.predictions_url) as http:
            response = http.post("/v1/auth/refresh", json={"refresh_token": saved.refresh_token})
        assert response.status_code == 401
        assert response.json()["code"] == "invalid_refresh_token"

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.metered
def test_sync_restores_a_valid_session_and_reads_without_renewal(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial = SecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        environment=integration_environment,
    )
    restored: SecureClient | None = None
    try:
        saved = initial.credentials
        changes: list[BearerCredentials] = []

        def refuse_to_sign(*_: object, **__: object) -> str:
            raise AssertionError("restoring a session must not ask the wallet to sign in")

        with monkeypatch.context() as patch:
            patch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)
            restored = SecureClient.create(
                private_key=deposit_wallet_private_key,
                wallet=deposit_wallet_address,
                credentials=saved,
                environment=integration_environment,
                on_credentials_changed=changes.append,
            )
        restored.list_open_orders().first_page()

        assert restored.credentials == saved
        assert changes == []
        assert restored.wallet.lower() == deposit_wallet_address.lower()
    finally:
        # Both clients share one session, so the second logout may be rejected.
        for client in (restored, initial):
            if client is not None:
                with contextlib.suppress(RequestRejectedError):
                    client.end_authentication()


@pytest.mark.integration
@pytest.mark.metered
def test_sync_saved_api_credentials_migrate_without_a_wallet_signature(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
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
        environment=integration_environment,
    )
    try:
        assert isinstance(client.credentials, BearerCredentials)
        client.list_open_orders().first_page()
    finally:
        client.end_authentication()


@pytest.mark.integration
@pytest.mark.metered
def test_saved_api_credentials_migrate_under_a_builder_key_and_keep_builder_signed_reads(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    builder_api_key: BuilderApiKey,
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = obtain_api_credentials(
        integration_environment, identity.signer_from_private_key(deposit_wallet_private_key)
    )

    def refuse_to_sign(*_: object, **__: object) -> str:
        raise AssertionError("migration must not ask the wallet to sign")

    monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)
    reads: list[httpx.Request] = []
    send = httpx.AsyncClient.send

    async def observe(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        if request.url.path == "/v1/me/orders":
            reads.append(request)
        return await send(self, request, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx.AsyncClient, "send", observe)

    async def run() -> None:
        client = await AsyncSecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            credentials=saved,
            api_key=builder_api_key,
            environment=integration_environment,
        )
        try:
            assert isinstance(client.credentials, BearerCredentials)
            await client.list_open_orders().first_page()
        finally:
            await client.end_authentication()

    asyncio.run(run())

    assert reads
    for request in reads:
        assert request.headers.get("Authorization", "").startswith("Bearer ")
        assert request.headers.get("POLY_BUILDER_API_KEY") == builder_api_key.key


@pytest.mark.integration
@pytest.mark.metered
@pytest.mark.parametrize(
    ("private_key_fixture", "wallet_fixture", "wallet_type"),
    [
        ("safe_wallet_private_key", "safe_wallet_address", "GNOSIS_SAFE"),
        ("proxy_wallet_private_key", "proxy_wallet_address", "POLY_PROXY"),
    ],
)
def test_saved_api_credentials_of_a_legacy_wallet_account_migrate_without_a_wallet_signature(
    private_key_fixture: str,
    wallet_fixture: str,
    wallet_type: str,
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    private_key: str = request.getfixturevalue(private_key_fixture)
    wallet: str = request.getfixturevalue(wallet_fixture)
    saved = obtain_api_credentials(
        integration_environment, identity.signer_from_private_key(private_key)
    )

    def refuse_to_sign(*_: object, **__: object) -> str:
        raise AssertionError("migration must not ask the wallet to sign")

    monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)

    async def run() -> None:
        client = await AsyncSecureClient.create(
            private_key=private_key,
            wallet=wallet,
            credentials=saved,
            environment=integration_environment,
        )
        try:
            assert client.wallet_type == wallet_type
            assert client.wallet.lower() == wallet.lower()
            await client.list_open_orders().first_page()
        finally:
            await client.end_authentication()

    asyncio.run(run())


@pytest.mark.integration
def test_unknown_saved_api_credentials_are_rejected_without_a_wallet_signature(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse_to_sign(*_: object, **__: object) -> str:
        raise AssertionError("migration must not ask the wallet to sign")

    monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)
    changes: list[BearerCredentials] = []
    unknown = ApiKeyCreds(
        key=str(uuid.uuid4()),
        secret=base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        passphrase=secrets.token_hex(32),
    )

    with pytest.raises(RequestRejectedError):
        SecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            credentials=unknown,
            environment=integration_environment,
            on_credentials_changed=changes.append,
        )
    assert changes == []

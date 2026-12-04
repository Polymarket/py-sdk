# pyright: reportPrivateUsage=false
"""Session lifecycle against the live authentication service.

Side effects: each metered test opens its own sessions and revokes them when it
ends. The challenge and rejected sign-in tests open no session.
The migration tests create or derive the signer's API credentials at a
dedicated nonce and exchange them; they are never revoked. The rejected
migration test sends random API credentials and opens no session.
The rebind tests move the Deposit Wallet signer's session to the signer's own
address and back; they place no orders.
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
    PolymarketError,
    PublicClient,
    RequestRejectedError,
    SecureClient,
    UserInputError,
)
from polymarket._internal.actions import identity
from polymarket._internal.environment import get_environment_config
from polymarket._internal.wallet import derive_beacon_deposit_wallet_address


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

    with (
        PublicClient(environment=integration_environment) as client,
        pytest.raises(UserInputError, match="cannot be used by this signer") as error,
    ):
        client.login(private_key=Account.create().key.hex(), wallet=wallet)

    assert isinstance(error.value.__cause__, RequestRejectedError)
    assert error.value.__cause__.code == "wallet_not_authorized"


@pytest.mark.integration
@pytest.mark.metered
def test_restored_session_reports_renewals_and_shares_explicit_ones(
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
            first, second = await asyncio.gather(
                restored._refresh_credentials(), restored._refresh_credentials()
            )
            assert first == second
            await restored.list_open_orders().first_page()
            return saved, changes, restored.credentials
        finally:
            await asyncio.gather(
                restored.end_authentication(),
                initial.end_authentication(),
                return_exceptions=True,
            )

    saved, changes, current = asyncio.run(run())

    # One renewal while restoring and one shared by both explicit calls.
    assert len(changes) == 2
    assert changes[-1] == current
    # Renewal keeps the refresh token.
    assert current.refresh_token == saved.refresh_token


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
def test_session_without_a_wallet_is_bound_without_a_signature(
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A fresh account keeps this sign-in independent of the test wallet's sessions.
    account = Account.create()
    with PublicClient(environment=integration_environment) as public:
        saved = public.login(private_key=account.key.hex())
    assert identity.parse_access_token_claims(saved.access_token).wallet is None

    def refuse_to_sign(*_: object, **__: object) -> str:
        raise AssertionError("binding a wallet must not ask the wallet to sign")

    monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)

    async def run() -> None:
        client = await AsyncSecureClient.create(
            private_key=account.key.hex(),
            wallet=account.address,
            credentials=saved,
            environment=integration_environment,
        )
        try:
            claims = identity.parse_access_token_claims(client.credentials.access_token)
            assert claims.wallet == account.address
            await client.list_open_orders().first_page()
        finally:
            await client.end_authentication()

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.metered
def test_session_without_a_wallet_skips_wallet_setup_until_upgraded(
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = Account.create()
    with PublicClient(environment=integration_environment) as public:
        saved = public.login(private_key=account.key.hex())
    changes: list[BearerCredentials] = []

    def refuse_to_sign(*_: object, **__: object) -> str:
        raise AssertionError("restoring a session must not ask the wallet to sign")

    monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)
    config = get_environment_config(integration_environment)
    default_wallet = derive_beacon_deposit_wallet_address(account.address, config.wallet_derivation)

    onboarding = SecureClient.create(
        private_key=account.key.hex(),
        credentials=saved,
        environment=integration_environment,
        wallet_setup=False,
        on_credentials_changed=changes.append,
    )
    client = onboarding
    try:
        # The session stays without a wallet, and the default wallet is not deployed.
        claims = identity.parse_access_token_claims(onboarding.credentials.access_token)
        assert claims.wallet is None
        assert onboarding.wallet.lower() == default_wallet.lower()
        assert onboarding.wallet_type == "DEPOSIT_WALLET"

        # Once onboarding completes, the session is bound without a signature.
        client = onboarding.upgrade_credentials(wallet=account.address)
        claims = identity.parse_access_token_claims(client.credentials.access_token)
        assert claims.wallet == account.address
        assert client.wallet == account.address
        assert client.wallet_type == "EOA"
        assert changes[-1] == client.credentials
        # The upgraded client owns the session, and the original one is closed.
        with pytest.raises(RuntimeError):
            _ = onboarding.credentials
        client.list_open_orders().first_page()
        renewed = client._refresh_credentials()
        assert identity.parse_access_token_claims(renewed.access_token).wallet == account.address
    finally:
        client.end_authentication()


@pytest.mark.integration
@pytest.mark.metered
def test_sign_in_without_wallet_setup_opens_a_session_without_a_wallet(
    integration_environment: Environment,
) -> None:
    account = Account.create()

    async def run() -> None:
        onboarding = await AsyncSecureClient.create(
            private_key=account.key.hex(),
            environment=integration_environment,
            wallet_setup=False,
        )
        client = onboarding
        try:
            claims = identity.parse_access_token_claims(onboarding.credentials.access_token)
            assert claims.wallet is None
            assert onboarding.wallet_type == "DEPOSIT_WALLET"

            client = await onboarding.upgrade_credentials(wallet=account.address)
            claims = identity.parse_access_token_claims(client.credentials.access_token)
            assert claims.wallet == account.address
            assert client.wallet_type == "EOA"
            await client.list_open_orders().first_page()
        finally:
            await client.end_authentication()

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.metered
def test_ended_session_no_longer_restores_a_client(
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

        with pytest.raises(RequestRejectedError) as rejection:
            await AsyncSecureClient.create(
                private_key=deposit_wallet_private_key,
                wallet=deposit_wallet_address,
                credentials=saved,
                environment=integration_environment,
            )

        # The rejection keeps no credentials in its message or chained cause.
        error = rejection.value
        assert saved.access_token not in str(error)
        assert saved.refresh_token not in str(error)
        assert error.__cause__ is None

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.metered
def test_renewing_a_session_ended_by_another_client_reports_the_rejection_once(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
) -> None:
    failures: list[PolymarketError] = []
    client = SecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        environment=integration_environment,
        on_refresh_failed=failures.append,
    )
    try:
        # Both clients share one session, so ending it here ends it for both.
        SecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            credentials=client.credentials,
            environment=integration_environment,
        ).end_authentication()

        for _ in range(2):
            with pytest.raises(RequestRejectedError):
                client._refresh_credentials()
    finally:
        client.close()

    assert len(failures) == 1
    assert isinstance(failures[0], RequestRejectedError)


@pytest.mark.integration
@pytest.mark.metered
def test_sync_restored_session_reports_renewals_and_reads(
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

        renewed = restored._refresh_credentials()
        assert renewed == restored.credentials
        # One renewal while restoring and one explicit.
        assert changes == [changes[0], renewed]
        # Renewal keeps the refresh token.
        assert renewed.refresh_token == saved.refresh_token
        claims = identity.parse_access_token_claims(renewed.access_token)
        assert claims.wallet is not None
        assert claims.wallet.lower() == deposit_wallet_address.lower()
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
            claims = identity.parse_access_token_claims(client.credentials.access_token)
            assert claims.wallet is not None
            assert claims.wallet.lower() == wallet.lower()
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


@pytest.mark.integration
@pytest.mark.metered
def test_sync_rebind_moves_the_session_between_wallets_of_the_signer(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signer = Account.from_key(deposit_wallet_private_key).address
    changes: list[BearerCredentials] = []
    client = SecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        environment=integration_environment,
        on_credentials_changed=changes.append,
    )
    try:
        assert client.wallet_type == "DEPOSIT_WALLET"
        refresh_token = client.credentials.refresh_token

        def refuse_to_sign(*_: object, **__: object) -> str:
            raise AssertionError("rebinding must not ask the wallet to sign in")

        monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)

        original = client
        client = original.upgrade_credentials(wallet=signer)
        # The new client owns the session, and the original one is closed.
        with pytest.raises(RuntimeError):
            _ = original.credentials
        _assert_bound(client, wallet=signer, wallet_type="EOA", refresh_token=refresh_token)
        assert changes[-1] == client.credentials
        client.list_open_orders().first_page()

        client = client.upgrade_credentials(wallet=deposit_wallet_address)
        _assert_bound(
            client,
            wallet=deposit_wallet_address,
            wallet_type="DEPOSIT_WALLET",
            refresh_token=refresh_token,
        )
        assert changes[-1] == client.credentials
        client.list_open_orders().first_page()

        renewed = client._refresh_credentials()
        renewed_wallet = identity.parse_access_token_claims(renewed.access_token).wallet
        assert renewed_wallet is not None
        assert renewed_wallet.lower() == deposit_wallet_address.lower()
    finally:
        client.end_authentication()


@pytest.mark.integration
@pytest.mark.metered
def test_rebind_moves_the_session_between_wallets_of_the_signer(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signer = Account.from_key(deposit_wallet_private_key).address

    async def run() -> None:
        client = await AsyncSecureClient.create(
            private_key=deposit_wallet_private_key,
            wallet=deposit_wallet_address,
            environment=integration_environment,
        )
        try:
            assert client.wallet_type == "DEPOSIT_WALLET"
            refresh_token = client.credentials.refresh_token

            def refuse_to_sign(*_: object, **__: object) -> str:
                raise AssertionError("rebinding must not ask the wallet to sign in")

            monkeypatch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)

            original = client
            client = await original.upgrade_credentials(wallet=signer)
            with pytest.raises(RuntimeError):
                _ = original.credentials
            _assert_bound(client, wallet=signer, wallet_type="EOA", refresh_token=refresh_token)
            await client.list_open_orders().first_page()

            client = await client.upgrade_credentials(wallet=deposit_wallet_address)
            _assert_bound(
                client,
                wallet=deposit_wallet_address,
                wallet_type="DEPOSIT_WALLET",
                refresh_token=refresh_token,
            )
            await client.list_open_orders().first_page()
        finally:
            await client.end_authentication()

    asyncio.run(run())


def _assert_bound(
    client: SecureClient | AsyncSecureClient,
    *,
    wallet: str,
    wallet_type: str,
    refresh_token: str,
) -> None:
    claims = identity.parse_access_token_claims(client.credentials.access_token)
    assert claims.wallet is not None
    assert claims.wallet.lower() == wallet.lower()
    assert client.wallet.lower() == wallet.lower()
    assert client.wallet_type == wallet_type
    # Binding keeps the refresh token.
    assert client.credentials.refresh_token == refresh_token

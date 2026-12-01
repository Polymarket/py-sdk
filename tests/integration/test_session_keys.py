# pyright: reportDeprecated=false
from __future__ import annotations

import asyncio
import contextlib
import re

import pytest
from _session_keys import (
    run_session_key_operation_when_ready,
    run_session_key_operation_when_ready_sync,
)
from eth_account import Account

from polymarket import (
    AcceptedOrder,
    AsyncSecureClient,
    BuilderApiKey,
    Environment,
    Market,
    PlatformApiKey,
    RelayerApiKey,
    SecureClient,
    SessionKeyKnownScope,
    UserInputError,
)
from polymarket._internal.actions import identity

pytestmark = pytest.mark.anyio


@pytest.mark.integration
@pytest.mark.metered
@pytest.mark.usefixtures("serial_session_key_wallet")
@pytest.mark.parametrize("api_key_fixture", ["builder_api_key", "relayer_api_key"])
async def test_session_key_authorizes_lists_trades_and_revokes(
    api_key_fixture: str,
    request: pytest.FixtureRequest,
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    tradable_market: Market,
    integration_environment: Environment,
) -> None:
    # Live side effects: authorizes an ephemeral session key with the default
    # scopes, places one post-only order, cancels it, and revokes the key.
    api_key: BuilderApiKey | RelayerApiKey = request.getfixturevalue(api_key_fixture)
    session_account = Account.create()
    session_private_key = "0x" + session_account.key.hex().removeprefix("0x")

    deposit_wallet_client = await AsyncSecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        api_key=api_key,
        environment=integration_environment,
    )
    authorization_attempted = False
    revocation_accepted = False
    try:
        authorization_attempted = True
        authorization = await run_session_key_operation_when_ready(
            lambda: deposit_wallet_client.authorize_session_key(address=session_account.address)
        )

        assert authorization.transaction.transaction_id is not None
        assert re.fullmatch(r"0x[0-9a-fA-F]{64}", str(authorization.transaction.transaction_hash))
        assert authorization.session_key.address.lower() == session_account.address.lower()
        assert authorization.session_key.scopes == (SessionKeyKnownScope.ALL,)

        active_session_keys = await deposit_wallet_client.fetch_session_keys()
        assert authorization.session_key in active_session_keys

        session_client: AsyncSecureClient | None = None
        order_id: str | None = None
        try:
            session_client = await AsyncSecureClient.create(
                private_key=session_private_key,
                wallet=deposit_wallet_address,
                environment=deposit_wallet_client.environment,
                api_key=api_key,
            )
            with pytest.raises(
                UserInputError,
                match=r"^Combos is not supported with Session Keys$",
            ):
                await session_client.request_combo_quote(
                    leg_position_ids=("1", "2"),
                    direction="BUY",
                    amount=1,
                )

            token_id = tradable_market.outcomes.yes.token_id
            price = tradable_market.trading.minimum_tick_size
            size = tradable_market.trading.minimum_order_size
            assert token_id is not None
            assert price is not None
            assert size is not None

            placed = await session_client.place_limit_order(
                token_id=str(token_id),
                price=price,
                size=size,
                side="BUY",
                post_only=True,
            )
            assert isinstance(placed, AcceptedOrder)
            order_id = str(placed.order_id)
            assert placed.status == "live"

            cancellation = await session_client.cancel_order(order_id=order_id)
            assert order_id in cancellation.canceled
            order_id = None

            await run_session_key_operation_when_ready(
                lambda: deposit_wallet_client.revoke_session_key(address=session_account.address)
            )
            revocation_accepted = True

            remaining_session_keys = await deposit_wallet_client.fetch_session_keys()
            assert all(
                session_key.address.lower() != session_account.address.lower()
                for session_key in remaining_session_keys
            )
        finally:
            if order_id is not None and session_client is not None:
                with contextlib.suppress(Exception):
                    await session_client.cancel_order(order_id=order_id)
            if session_client is not None:
                await session_client.close()
    finally:
        try:
            # Best-effort cleanup only runs after a failure; keep that error visible.
            if authorization_attempted and not revocation_accepted:
                with contextlib.suppress(Exception):
                    await run_session_key_operation_when_ready(
                        lambda: deposit_wallet_client.revoke_session_key(
                            address=session_account.address
                        )
                    )
        finally:
            await deposit_wallet_client.close()


@pytest.mark.integration
@pytest.mark.metered
@pytest.mark.usefixtures("serial_session_key_wallet")
@pytest.mark.parametrize("with_platform_key", [False, True], ids=["no_key", "platform_api_key"])
async def test_restored_session_authorizes_and_revokes_a_session_key(
    with_platform_key: bool,
    request: pytest.FixtureRequest,
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Live side effects: opens a session, restores it, authorizes an ephemeral
    # session key with the default scopes and revokes it. Places no order.
    platform_api_key: PlatformApiKey | None = (
        request.getfixturevalue("platform_api_key") if with_platform_key else None
    )
    session_address = Account.create().address

    initial = await AsyncSecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        platform_api_key=platform_api_key,
        environment=integration_environment,
    )
    restored: AsyncSecureClient | None = None
    authorization_attempted = False
    revocation_accepted = False
    try:

        def refuse_to_sign(*_: object, **__: object) -> str:
            raise AssertionError("restoring a session must not ask the wallet to sign in")

        with monkeypatch.context() as patch:
            patch.setattr(identity, "sign_ownership_challenge", refuse_to_sign)
            restored = await AsyncSecureClient.create(
                private_key=deposit_wallet_private_key,
                wallet=deposit_wallet_address,
                credentials=initial.credentials,
                platform_api_key=platform_api_key,
                environment=integration_environment,
            )
        owner = restored

        authorization_attempted = True
        authorization = await run_session_key_operation_when_ready(
            lambda: owner.authorize_session_key(address=session_address)
        )
        assert authorization.session_key.address.lower() == session_address.lower()
        assert authorization.session_key.scopes == (SessionKeyKnownScope.ALL,)
        assert authorization.session_key in await owner.fetch_session_keys()

        await run_session_key_operation_when_ready(
            lambda: owner.revoke_session_key(address=session_address)
        )
        revocation_accepted = True
        assert all(
            session_key.address.lower() != session_address.lower()
            for session_key in await owner.fetch_session_keys()
        )
    finally:
        try:
            # Best-effort cleanup only runs after a failure; keep that error visible.
            if restored is not None and authorization_attempted and not revocation_accepted:
                cleanup_owner = restored
                with contextlib.suppress(Exception):
                    await run_session_key_operation_when_ready(
                        lambda: cleanup_owner.revoke_session_key(address=session_address)
                    )
        finally:
            # Both clients share one session, so the second logout may be rejected.
            await asyncio.gather(
                *(
                    client.end_authentication()
                    for client in (restored, initial)
                    if client is not None
                ),
                return_exceptions=True,
            )


@pytest.mark.integration
@pytest.mark.metered
@pytest.mark.usefixtures("serial_session_key_wallet")
def test_sync_session_key_authorizes_lists_and_revokes(
    deposit_wallet_private_key: str,
    deposit_wallet_address: str,
    integration_environment: Environment,
) -> None:
    # Live side effects: authorizes an ephemeral session key with the default
    # scopes on the session alone and revokes it. Places no order.
    session_address = Account.create().address
    client = SecureClient.create(
        private_key=deposit_wallet_private_key,
        wallet=deposit_wallet_address,
        environment=integration_environment,
    )
    authorization_attempted = False
    revocation_accepted = False
    try:
        authorization_attempted = True
        authorization = run_session_key_operation_when_ready_sync(
            lambda: client.authorize_session_key(address=session_address)
        )
        assert authorization.transaction.transaction_id is not None
        assert authorization.session_key.address.lower() == session_address.lower()
        assert authorization.session_key in client.fetch_session_keys()

        run_session_key_operation_when_ready_sync(
            lambda: client.revoke_session_key(address=session_address)
        )
        revocation_accepted = True
        assert all(
            session_key.address.lower() != session_address.lower()
            for session_key in client.fetch_session_keys()
        )
    finally:
        try:
            if authorization_attempted and not revocation_accepted:
                with contextlib.suppress(Exception):
                    run_session_key_operation_when_ready_sync(
                        lambda: client.revoke_session_key(address=session_address)
                    )
        finally:
            client.end_authentication()

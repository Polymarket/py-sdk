"""Order heartbeats against the live service.

Side effects: each test signs in a freshly generated account without a wallet,
which arms that account's cancel-all deadline. The deadline cannot be disarmed,
but the account has no orders, so it cancels nothing. The session is ended.
"""

import asyncio

import pytest
from eth_account import Account

from polymarket import (
    AsyncSecureClient,
    Environment,
    OrderHeartbeatMismatchError,
    SecureClient,
)


@pytest.mark.integration
@pytest.mark.metered
def test_sync_heartbeats_chain_and_recover_from_a_stale_id(
    integration_environment: Environment,
) -> None:
    account = Account.create()
    client = SecureClient.create(
        private_key=account.key.hex(),
        wallet=account.address,
        environment=integration_environment,
    )
    try:
        first = client.send_order_heartbeat()
        second = client.send_order_heartbeat(heartbeat_id=first.heartbeat_id)
        assert second.heartbeat_id != first.heartbeat_id

        # A stale ID is rejected with the ID the server expects next.
        with pytest.raises(OrderHeartbeatMismatchError) as mismatch:
            client.send_order_heartbeat(heartbeat_id=first.heartbeat_id)
        assert mismatch.value.heartbeat_id == second.heartbeat_id
        recovered = client.send_order_heartbeat(heartbeat_id=mismatch.value.heartbeat_id)
        assert recovered.heartbeat_id != second.heartbeat_id
    finally:
        client.end_authentication()


@pytest.mark.integration
@pytest.mark.metered
def test_heartbeats_chain_and_recover_from_a_stale_id(
    integration_environment: Environment,
) -> None:
    async def run() -> None:
        account = Account.create()
        client = await AsyncSecureClient.create(
            private_key=account.key.hex(),
            wallet=account.address,
            environment=integration_environment,
        )
        try:
            first = await client.send_order_heartbeat()
            second = await client.send_order_heartbeat(heartbeat_id=first.heartbeat_id)
            assert second.heartbeat_id != first.heartbeat_id

            with pytest.raises(OrderHeartbeatMismatchError) as mismatch:
                await client.send_order_heartbeat(heartbeat_id=first.heartbeat_id)
            assert mismatch.value.heartbeat_id == second.heartbeat_id
            recovered = await client.send_order_heartbeat(heartbeat_id=mismatch.value.heartbeat_id)
            assert recovered.heartbeat_id != second.heartbeat_id
        finally:
            await client.end_authentication()

    asyncio.run(run())

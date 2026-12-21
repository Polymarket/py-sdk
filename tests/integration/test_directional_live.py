"""Live directional collateral-return and threshold-pair tests.

Mirrors the TypeScript SDK directional integration suite. Both tests run only
against an explicitly configured staging environment and the directional event
in ``POLYMARKET_DCR_EVENT_ID``, which needs at least three buckets.
``test_plan_directional_return_and_split_live`` only requests plans and changes
nothing.

Metered side effects:
- ``test_directional_pair_round_trip_live`` splits 1.000000 pUSD into two
  threshold markets, merges the resulting directional pair, rebuilds it by
  executing a planned split, merges it again, re-splits it directly, then
  merges both thresholds back. The wallet ends with its starting balances.
"""

import asyncio
from collections.abc import Callable
from urllib.parse import urlsplit

import pytest

from polymarket import (
    ActivityType,
    AsyncSecureClient,
    CollateralReturnOperationKind,
    CollateralReturnScope,
)
from polymarket._internal.actions.relayer.calls import (
    decode_erc1155_balance_of_batch_result,
    erc1155_balance_of_batch_call,
)
from polymarket._internal.environment import PRODUCTION_CONFIG, get_environment_config
from polymarket.types import EvmAddress

pytestmark = pytest.mark.anyio

_AMOUNT = 1_000_000
_LOW_LINE = 1
_HIGH_LINE = 2


def _require_staging(client: AsyncSecureClient) -> None:
    gateway = get_environment_config(client.environment).predictions_url
    if urlsplit(gateway).hostname == urlsplit(PRODUCTION_CONFIG.predictions_url).hostname:
        pytest.skip("Directional tests require a configured staging gateway")


def _threshold_condition_id(event_id: str, line: int) -> str:
    # Threshold conditions set the high bit of their uint16 descriptor.
    return f"{event_id}{0x8000 | line:04x}"


def _position_id(condition_id: str, outcome_index: int) -> str:
    return str(int(condition_id + "00", 16) | outcome_index)


async def _balances(client: AsyncSecureClient, ids: list[str]) -> list[int]:
    call = erc1155_balance_of_batch_call(
        token_address=EvmAddress(get_environment_config(client.environment).position_manager),
        owners=[client.wallet] * len(ids),
        token_ids=ids,
    )
    return list(
        decode_erc1155_balance_of_batch_result(
            await client._ctx.rpc.eth_call(to=call.to, data=call.data)  # pyright: ignore[reportPrivateUsage]
        )
    )


@pytest.mark.integration
async def test_plan_directional_return_and_split_live(
    deposit_wallet_client: AsyncSecureClient, require_env: Callable[[str], str]
) -> None:
    _require_staging(deposit_wallet_client)
    event_id = require_env("POLYMARKET_DCR_EVENT_ID")

    plan = await deposit_wallet_client.plan_collateral_return(scope="directional")
    assert plan.scope == CollateralReturnScope.DIRECTIONAL
    assert plan.wallet.lower() == str(deposit_wallet_client.wallet).lower()
    assert len(plan.router_calls) == plan.operation_count

    # Any condition of the event scopes the plan: use threshold line 1.
    split = await deposit_wallet_client.plan_directional_split(
        max_spend=1, condition_id=_threshold_condition_id(event_id[:60].lower(), _LOW_LINE)
    )
    assert split.scope == CollateralReturnScope.DIRECTIONAL_SPLIT
    assert len(split.router_calls) == split.operation_count
    assert 0 <= split.required_pusd_input <= 1
    assert all(
        operation.kind == CollateralReturnOperationKind.SPLIT_DIRECTIONAL
        for operation in split.operations
    )


@pytest.mark.integration
@pytest.mark.metered
async def test_directional_pair_round_trip_live(
    deposit_wallet_client: AsyncSecureClient, require_env: Callable[[str], str]
) -> None:
    client = deposit_wallet_client
    _require_staging(client)
    event_id = require_env("POLYMARKET_DCR_EVENT_ID")[:60].lower()
    low = _threshold_condition_id(event_id, _LOW_LINE)
    high = _threshold_condition_id(event_id, _HIGH_LINE)
    above = _position_id(low, 0)
    below = _position_id(high, 1)
    ids = [above, _position_id(low, 1), _position_id(high, 0), below]
    assert await _balances(client, ids) == [0, 0, 0, 0]

    await (await client.split_position(condition_id=low, amount=_AMOUNT)).wait()
    await (await client.split_position(condition_id=high, amount=_AMOUNT)).wait()

    merge = await client.merge_positions(above_position_id=above, below_position_id=below)
    outcome = await merge.wait()
    assert await _balances(client, ids) == [0, _AMOUNT, _AMOUNT, 0]

    # The activity row keys its condition ID on the 29-byte event ID.
    for _ in range(30):
        page = await client.list_activity(
            user=str(client.wallet), activity_types=[ActivityType.DIRECTIONAL_MERGE]
        ).first_page()
        row = next(
            (item for item in page.items if item.transaction_hash == outcome.transaction_hash),
            None,
        )
        if row is not None:
            assert getattr(row, "event_id", None) == event_id
            break
        await asyncio.sleep(1)
    else:
        pytest.fail("The directional merge did not appear in activity")

    # Execute a server-planned split: the event's only splittable range is the
    # pair just merged, so the plan rebuilds it from pUSD and bucket YES.
    plan = await client.plan_directional_split(max_spend=1, condition_id=low)
    assert plan.router_calls
    await (await client.execute_plan(plan=plan)).wait()
    assert await _balances(client, ids) == [_AMOUNT] * 4
    await (await client.merge_positions(above_position_id=above, below_position_id=below)).wait()
    assert await _balances(client, ids) == [0, _AMOUNT, _AMOUNT, 0]

    await (
        await client.split_position(
            above_position_id=above, below_position_id=below, amount=_AMOUNT
        )
    ).wait()
    assert await _balances(client, ids) == [_AMOUNT] * 4

    await (await client.merge_positions(condition_id=low, amount=_AMOUNT)).wait()
    await (await client.merge_positions(condition_id=high, amount=_AMOUNT)).wait()
    assert await _balances(client, ids) == [0, 0, 0, 0]

"""Prepare directional Router calls from local identities and fresh wallet balances."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from polymarket._internal.actions.relayer.calls import (
    MAX_UINT256,
    TransactionCall,
    decode_erc20_balance_of_result,
    decode_erc1155_balance_of_batch_result,
    erc20_balance_of_call,
    erc1155_balance_of_batch_call,
    router_compose_threshold_call,
    router_convert_call,
    router_decompose_threshold_call,
    router_horizontal_merge_call,
    router_horizontal_split_call,
    router_merge_directional_call,
    router_split_directional_call,
)
from polymarket._internal.context import AsyncSecureClientContext, SyncSecureClientContext
from polymarket.directional import (
    decode_directional_event_id,
    decode_position_id,
    derive_directional_bucket_positions,
    derive_directional_threshold_positions,
    normalize_directional_event_id,
)
from polymarket.errors import UnexpectedResponseError, UserInputError
from polymarket.models.directional import ThresholdSideInput
from polymarket.models.types import DirectionalEventId, PositionId
from polymarket.types import EvmAddress


@dataclass(frozen=True, slots=True)
class DirectionalPairContext:
    event_id: DirectionalEventId
    low_line: int
    high_line: int
    above_position_id: PositionId
    below_position_id: PositionId


def resolve_directional_pair(position_id_a: str, position_id_b: str) -> DirectionalPairContext:
    first, second = decode_position_id(position_id_a), decode_position_id(position_id_b)
    if first.kind != "line" or second.kind != "line":
        raise UserInputError("Expected two directional threshold position IDs")
    above, below = (first, second) if first.side == "above" else (second, first)
    if (
        above.side != "above"
        or below.side != "below"
        or above.event_id != below.event_id
        or above.index >= below.index
    ):
        raise UserInputError(
            "Expected ABOVE on a lower threshold and BELOW on a higher threshold of the same event"
        )
    return DirectionalPairContext(
        event_id=above.event_id,
        low_line=above.index,
        high_line=below.index,
        above_position_id=PositionId(str(int(position_id_a if above is first else position_id_b))),
        below_position_id=PositionId(str(int(position_id_b if below is second else position_id_a))),
    )


def validate_directional_amount(amount: object) -> int | Literal["max"]:
    if amount == "max":
        return "max"
    if isinstance(amount, bool) or not isinstance(amount, int) or not 0 < amount <= MAX_UINT256:
        raise UserInputError(
            "amount must be a positive uint256 int in six-decimal base units or 'max'"
        )
    return amount


def resolve_available_directional_amount(
    balances: Sequence[int], requested: int | Literal["max"]
) -> int:
    requested = validate_directional_amount(requested)
    if not balances:
        raise UserInputError("Expected at least one required asset")
    maximum = min(balances)
    if maximum <= 0:
        raise UserInputError("You have no balance of a required asset")
    if requested == "max":
        return maximum
    if requested > maximum:
        raise UserInputError(
            f"Requested amount {requested} exceeds the available balance {maximum}"
        )
    return requested


def event_yes_position_ids(event_id: str) -> list[PositionId]:
    event = normalize_directional_event_id(event_id)
    return [
        derive_directional_bucket_positions(event, index).yes_position_id
        for index in range(decode_directional_event_id(event).bucket_count + 1)
    ]


def bucket_range_position_ids(event_id: str, low_line: int, high_line: int) -> list[PositionId]:
    derive_directional_threshold_positions(event_id, low_line)
    derive_directional_threshold_positions(event_id, high_line)
    if low_line >= high_line:
        raise UserInputError("The ABOVE threshold must be lower than the BELOW threshold")
    return [
        derive_directional_bucket_positions(event_id, index).yes_position_id
        for index in range(low_line, high_line)
    ]


def threshold_basket_position_ids(
    event_id: str, line: int, side: ThresholdSideInput
) -> list[PositionId]:
    _threshold_position_id(event_id, line, side)
    count = decode_directional_event_id(event_id).bucket_count
    indexes = list(range(line, count)) if side == "above" else [*range(line), count]
    return [
        derive_directional_bucket_positions(event_id, index).yes_position_id for index in indexes
    ]


def _threshold_position_id(event_id: str, line: int, side: ThresholdSideInput) -> PositionId:
    positions = derive_directional_threshold_positions(event_id, line)
    if side == "above":
        return positions.above_position_id
    if side == "below":
        return positions.below_position_id
    raise UserInputError("side must be 'above' or 'below'")


async def read_directional_position_balances(
    ctx: AsyncSecureClientContext, ids: Sequence[str]
) -> list[int]:
    balances: list[int] = []
    for start in range(0, len(ids), 200):
        chunk = list(ids[start : start + 200])
        call = erc1155_balance_of_batch_call(
            token_address=EvmAddress(ctx.environment_config.position_manager),
            owners=[ctx.wallet] * len(chunk),
            token_ids=chunk,
        )
        response = decode_erc1155_balance_of_batch_result(
            await ctx.rpc.eth_call(to=call.to, data=call.data)
        )
        if len(response) != len(chunk):
            raise UnexpectedResponseError("Expected one balance per position")
        balances.extend(response)
    return balances


def read_directional_position_balances_sync(
    ctx: SyncSecureClientContext, ids: Sequence[str]
) -> list[int]:
    balances: list[int] = []
    for start in range(0, len(ids), 200):
        chunk = list(ids[start : start + 200])
        call = erc1155_balance_of_batch_call(
            token_address=EvmAddress(ctx.environment_config.position_manager),
            owners=[ctx.wallet] * len(chunk),
            token_ids=chunk,
        )
        response = decode_erc1155_balance_of_batch_result(
            ctx.rpc.eth_call(to=call.to, data=call.data)
        )
        if len(response) != len(chunk):
            raise UnexpectedResponseError("Expected one balance per position")
        balances.extend(response)
    return balances


async def resolve_directional_basket_amount(
    ctx: AsyncSecureClientContext, ids: Sequence[str], amount: int | Literal["max"]
) -> int:
    requested = validate_directional_amount(amount)
    return resolve_available_directional_amount(
        await read_directional_position_balances(ctx, ids), requested
    )


def resolve_directional_basket_amount_sync(
    ctx: SyncSecureClientContext, ids: Sequence[str], amount: int | Literal["max"]
) -> int:
    requested = validate_directional_amount(amount)
    return resolve_available_directional_amount(
        read_directional_position_balances_sync(ctx, ids), requested
    )


async def resolve_directional_split_amount(
    ctx: AsyncSecureClientContext, ids: Sequence[str], amount: int | Literal["max"]
) -> int:
    requested = validate_directional_amount(amount)
    balances = await read_directional_position_balances(ctx, ids)
    call = erc20_balance_of_call(
        token_address=EvmAddress(ctx.environment_config.collateral_token), owner=ctx.wallet
    )
    balances.append(
        decode_erc20_balance_of_result(await ctx.rpc.eth_call(to=call.to, data=call.data))
    )
    return resolve_available_directional_amount(balances, requested)


def resolve_directional_split_amount_sync(
    ctx: SyncSecureClientContext, ids: Sequence[str], amount: int | Literal["max"]
) -> int:
    requested = validate_directional_amount(amount)
    balances = read_directional_position_balances_sync(ctx, ids)
    call = erc20_balance_of_call(
        token_address=EvmAddress(ctx.environment_config.collateral_token), owner=ctx.wallet
    )
    balances.append(decode_erc20_balance_of_result(ctx.rpc.eth_call(to=call.to, data=call.data)))
    return resolve_available_directional_amount(balances, requested)


async def build_merge_directional_call(
    ctx: AsyncSecureClientContext,
    position_id_a: str,
    position_id_b: str,
    amount: int | Literal["max"] = "max",
) -> TransactionCall:
    pair = resolve_directional_pair(position_id_a, position_id_b)
    resolved = await resolve_directional_basket_amount(
        ctx, [pair.above_position_id, pair.below_position_id], amount
    )
    return router_merge_directional_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=pair.event_id,
        low_line=pair.low_line,
        high_line=pair.high_line,
        amount=resolved,
    )


def build_merge_directional_call_sync(
    ctx: SyncSecureClientContext,
    position_id_a: str,
    position_id_b: str,
    amount: int | Literal["max"] = "max",
) -> TransactionCall:
    pair = resolve_directional_pair(position_id_a, position_id_b)
    resolved = resolve_directional_basket_amount_sync(
        ctx, [pair.above_position_id, pair.below_position_id], amount
    )
    return router_merge_directional_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=pair.event_id,
        low_line=pair.low_line,
        high_line=pair.high_line,
        amount=resolved,
    )


async def build_split_directional_call(
    ctx: AsyncSecureClientContext,
    position_id_a: str,
    position_id_b: str,
    amount: int | Literal["max"] = "max",
) -> TransactionCall:
    pair = resolve_directional_pair(position_id_a, position_id_b)
    resolved = await resolve_directional_split_amount(
        ctx, bucket_range_position_ids(pair.event_id, pair.low_line, pair.high_line), amount
    )
    return router_split_directional_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=pair.event_id,
        low_line=pair.low_line,
        high_line=pair.high_line,
        amount=resolved,
    )


def build_split_directional_call_sync(
    ctx: SyncSecureClientContext,
    position_id_a: str,
    position_id_b: str,
    amount: int | Literal["max"] = "max",
) -> TransactionCall:
    pair = resolve_directional_pair(position_id_a, position_id_b)
    resolved = resolve_directional_split_amount_sync(
        ctx, bucket_range_position_ids(pair.event_id, pair.low_line, pair.high_line), amount
    )
    return router_split_directional_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=pair.event_id,
        low_line=pair.low_line,
        high_line=pair.high_line,
        amount=resolved,
    )


def build_split_event_positions_call(
    ctx: AsyncSecureClientContext | SyncSecureClientContext, *, event_id: str, amount: int
) -> TransactionCall:
    requested = validate_directional_amount(amount)
    if requested == "max":
        raise UserInputError("Event splitting requires an explicit collateral amount")
    return router_horizontal_split_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=event_id,
        amount=requested,
    )


async def build_merge_event_positions_call(
    ctx: AsyncSecureClientContext, *, event_id: str, amount: int | Literal["max"] = "max"
) -> TransactionCall:
    resolved = await resolve_directional_basket_amount(
        ctx, event_yes_position_ids(event_id), amount
    )
    return router_horizontal_merge_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=event_id,
        amount=resolved,
    )


def build_merge_event_positions_call_sync(
    ctx: SyncSecureClientContext, *, event_id: str, amount: int | Literal["max"] = "max"
) -> TransactionCall:
    resolved = resolve_directional_basket_amount_sync(ctx, event_yes_position_ids(event_id), amount)
    return router_horizontal_merge_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=event_id,
        amount=resolved,
    )


def _convert_position(position_id: str) -> tuple[DirectionalEventId, int]:
    position = decode_position_id(position_id)
    if position.kind not in ("bucket", "void") or position.side != "no":
        raise UserInputError("Expected a directional bucket NO position, including Void NO")
    return position.event_id, position.index


async def build_convert_position_call(
    ctx: AsyncSecureClientContext, *, position_id: str, amount: int | Literal["max"] = "max"
) -> TransactionCall:
    event_id, index = _convert_position(position_id)
    resolved = await resolve_directional_basket_amount(ctx, [position_id], amount)
    return router_convert_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=event_id,
        condition_index=index,
        amount=resolved,
    )


def build_convert_position_call_sync(
    ctx: SyncSecureClientContext, *, position_id: str, amount: int | Literal["max"] = "max"
) -> TransactionCall:
    event_id, index = _convert_position(position_id)
    resolved = resolve_directional_basket_amount_sync(ctx, [position_id], amount)
    return router_convert_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=event_id,
        condition_index=index,
        amount=resolved,
    )


async def build_compose_threshold_call(
    ctx: AsyncSecureClientContext,
    *,
    event_id: str,
    line: int,
    side: ThresholdSideInput,
    amount: int | Literal["max"],
) -> TransactionCall:
    resolved = await resolve_directional_basket_amount(
        ctx, threshold_basket_position_ids(event_id, line, side), amount
    )
    return router_compose_threshold_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=event_id,
        line=line,
        side=side,
        amount=resolved,
    )


def build_compose_threshold_call_sync(
    ctx: SyncSecureClientContext,
    *,
    event_id: str,
    line: int,
    side: ThresholdSideInput,
    amount: int | Literal["max"],
) -> TransactionCall:
    resolved = resolve_directional_basket_amount_sync(
        ctx, threshold_basket_position_ids(event_id, line, side), amount
    )
    return router_compose_threshold_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=event_id,
        line=line,
        side=side,
        amount=resolved,
    )


async def build_decompose_threshold_call(
    ctx: AsyncSecureClientContext,
    *,
    event_id: str,
    line: int,
    side: ThresholdSideInput,
    amount: int | Literal["max"],
) -> TransactionCall:
    resolved = await resolve_directional_basket_amount(
        ctx, [_threshold_position_id(event_id, line, side)], amount
    )
    return router_decompose_threshold_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=event_id,
        line=line,
        side=side,
        amount=resolved,
    )


def build_decompose_threshold_call_sync(
    ctx: SyncSecureClientContext,
    *,
    event_id: str,
    line: int,
    side: ThresholdSideInput,
    amount: int | Literal["max"],
) -> TransactionCall:
    resolved = resolve_directional_basket_amount_sync(
        ctx, [_threshold_position_id(event_id, line, side)], amount
    )
    return router_decompose_threshold_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=event_id,
        line=line,
        side=side,
        amount=resolved,
    )

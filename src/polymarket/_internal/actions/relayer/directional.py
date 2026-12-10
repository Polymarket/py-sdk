"""Directional threshold pair Router calls sized from fresh wallet balances."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, TypeGuard

from polymarket._internal.actions.relayer.calls import (
    MAX_UINT256,
    TransactionCall,
    decode_erc20_balance_of_result,
    decode_erc1155_balance_of_batch_result,
    erc20_balance_of_call,
    erc1155_balance_of_batch_call,
    router_merge_directional_call,
    router_split_directional_call,
)
from polymarket._internal.context import AsyncSecureClientContext, SyncSecureClientContext
from polymarket._internal.directional import (
    derive_bucket_yes_position_id,
    parse_threshold_position,
)
from polymarket.errors import UnexpectedResponseError, UserInputError
from polymarket.models.types import DirectionalEventId, PositionId
from polymarket.types import EvmAddress

# Bounds each balance read for events with many buckets.
_BALANCE_BATCH_SIZE = 200


@dataclass(frozen=True, slots=True)
class DirectionalPair:
    event_id: DirectionalEventId
    low_line: int
    high_line: int
    above_position_id: PositionId
    below_position_id: PositionId
    amount: int | Literal["max"]

    @property
    def middle_bucket_ids(self) -> list[PositionId]:
        return [
            derive_bucket_yes_position_id(self.event_id, index)
            for index in range(self.low_line, self.high_line)
        ]


def require_split_signer(ctx: AsyncSecureClientContext | SyncSecureClientContext) -> None:
    """Reject session keys, which cannot spend the pUSD every split consumes."""
    if ctx.signer_type == "SESSION_KEY":
        raise UserInputError("Directional splits require an owner signer")


def _parse_threshold_pair(
    above_position_id: str, below_position_id: str, amount: int | Literal["max"]
) -> DirectionalPair:
    above = parse_threshold_position(above_position_id, outcome_index=0)
    below = parse_threshold_position(below_position_id, outcome_index=1)
    if above.event_id != below.event_id or above.line >= below.line:
        raise UserInputError(
            "Expected BELOW on a higher line than ABOVE in the same directional event"
        )
    return DirectionalPair(
        event_id=above.event_id,
        low_line=above.line,
        high_line=below.line,
        above_position_id=above.position_id,
        below_position_id=below.position_id,
        amount=amount,
    )


def _is_pair_amount(amount: object) -> TypeGuard[int]:
    return isinstance(amount, int) and not isinstance(amount, bool) and 0 < amount <= MAX_UINT256


def parse_split_directional_pair(
    *, above_position_id: str, below_position_id: str, amount: object
) -> DirectionalPair:
    """Parse a split request, which requires an explicit amount."""
    if not _is_pair_amount(amount):
        raise UserInputError("amount must be a positive int in six-decimal base units")
    return _parse_threshold_pair(above_position_id, below_position_id, amount)


def parse_merge_directional_pair(
    *, above_position_id: str, below_position_id: str, amount: object
) -> DirectionalPair:
    """Parse a merge request, whose amount may be ``"max"``."""
    if amount == "max":
        return _parse_threshold_pair(above_position_id, below_position_id, "max")
    if not _is_pair_amount(amount):
        raise UserInputError("amount must be a positive int in six-decimal base units or 'max'")
    return _parse_threshold_pair(above_position_id, below_position_id, amount)


def resolve_directional_amount(
    balances: Sequence[tuple[str, int]], requested: int | Literal["max"]
) -> int:
    asset, available = min(balances, key=lambda item: item[1])
    if available <= 0:
        raise UserInputError(f"You have no {asset} balance")
    if requested == "max":
        return available
    if requested > available:
        raise UserInputError(
            f"Requested amount {requested} exceeds the available {asset} balance {available}"
        )
    return requested


def _balance_batches(
    ctx: AsyncSecureClientContext | SyncSecureClientContext, ids: Sequence[PositionId]
) -> list[tuple[int, TransactionCall]]:
    batches: list[tuple[int, TransactionCall]] = []
    for start in range(0, len(ids), _BALANCE_BATCH_SIZE):
        chunk = [str(position_id) for position_id in ids[start : start + _BALANCE_BATCH_SIZE]]
        batches.append(
            (
                len(chunk),
                erc1155_balance_of_batch_call(
                    token_address=EvmAddress(ctx.environment_config.position_manager),
                    owners=[ctx.wallet] * len(chunk),
                    token_ids=chunk,
                ),
            )
        )
    return batches


def _decode_batch(data: str, expected: int) -> list[int]:
    balances = decode_erc1155_balance_of_batch_result(data)
    if len(balances) != expected:
        raise UnexpectedResponseError("Expected one balance per position")
    return list(balances)


def _collateral_balance_call(
    ctx: AsyncSecureClientContext | SyncSecureClientContext,
) -> TransactionCall:
    return erc20_balance_of_call(
        token_address=EvmAddress(ctx.environment_config.collateral_token), owner=ctx.wallet
    )


async def _read_balances(ctx: AsyncSecureClientContext, ids: Sequence[PositionId]) -> list[int]:
    balances: list[int] = []
    for expected, call in _balance_batches(ctx, ids):
        balances.extend(_decode_batch(await ctx.rpc.eth_call(to=call.to, data=call.data), expected))
    return balances


def _read_balances_sync(ctx: SyncSecureClientContext, ids: Sequence[PositionId]) -> list[int]:
    balances: list[int] = []
    for expected, call in _balance_batches(ctx, ids):
        balances.extend(_decode_batch(ctx.rpc.eth_call(to=call.to, data=call.data), expected))
    return balances


def _split_assets(
    pair: DirectionalPair, collateral: int, buckets: Sequence[int]
) -> list[tuple[str, int]]:
    return [("pUSD", collateral)] + [
        (f"bucket {pair.low_line + offset} YES", balance) for offset, balance in enumerate(buckets)
    ]


def _merge_assets(balances: Sequence[int]) -> list[tuple[str, int]]:
    above, below = balances
    return [("ABOVE position", above), ("BELOW position", below)]


def _split_call(
    ctx: AsyncSecureClientContext | SyncSecureClientContext, pair: DirectionalPair, amount: int
) -> TransactionCall:
    return router_split_directional_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=pair.event_id,
        low_line=pair.low_line,
        high_line=pair.high_line,
        amount=amount,
    )


def _merge_call(
    ctx: AsyncSecureClientContext | SyncSecureClientContext, pair: DirectionalPair, amount: int
) -> TransactionCall:
    return router_merge_directional_call(
        router=EvmAddress(ctx.environment_config.protocol_v2_router),
        event_id=pair.event_id,
        low_line=pair.low_line,
        high_line=pair.high_line,
        amount=amount,
    )


async def build_split_directional_call(
    ctx: AsyncSecureClientContext, pair: DirectionalPair
) -> TransactionCall:
    require_split_signer(ctx)
    collateral_call = _collateral_balance_call(ctx)
    collateral = decode_erc20_balance_of_result(
        await ctx.rpc.eth_call(to=collateral_call.to, data=collateral_call.data)
    )
    buckets = await _read_balances(ctx, pair.middle_bucket_ids)
    amount = resolve_directional_amount(_split_assets(pair, collateral, buckets), pair.amount)
    return _split_call(ctx, pair, amount)


def build_split_directional_call_sync(
    ctx: SyncSecureClientContext, pair: DirectionalPair
) -> TransactionCall:
    require_split_signer(ctx)
    collateral_call = _collateral_balance_call(ctx)
    collateral = decode_erc20_balance_of_result(
        ctx.rpc.eth_call(to=collateral_call.to, data=collateral_call.data)
    )
    buckets = _read_balances_sync(ctx, pair.middle_bucket_ids)
    amount = resolve_directional_amount(_split_assets(pair, collateral, buckets), pair.amount)
    return _split_call(ctx, pair, amount)


async def build_merge_directional_call(
    ctx: AsyncSecureClientContext, pair: DirectionalPair
) -> TransactionCall:
    balances = await _read_balances(ctx, [pair.above_position_id, pair.below_position_id])
    amount = resolve_directional_amount(_merge_assets(balances), pair.amount)
    return _merge_call(ctx, pair, amount)


def build_merge_directional_call_sync(
    ctx: SyncSecureClientContext, pair: DirectionalPair
) -> TransactionCall:
    balances = _read_balances_sync(ctx, [pair.above_position_id, pair.below_position_id])
    amount = resolve_directional_amount(_merge_assets(balances), pair.amount)
    return _merge_call(ctx, pair, amount)


__all__ = [
    "DirectionalPair",
    "build_merge_directional_call",
    "build_merge_directional_call_sync",
    "build_split_directional_call",
    "build_split_directional_call_sync",
    "parse_merge_directional_pair",
    "parse_split_directional_pair",
    "require_split_signer",
]

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import cast

import httpx

from polymarket._internal.actions.orders._numeric import coerce_positive_decimal
from polymarket._internal.actions.relayer.calls import TransactionCall
from polymarket._internal.actions.relayer.directional import require_split_signer
from polymarket._internal.actions.relayer.gasless import (
    build_signed_deposit_wallet_payload,
    build_signed_deposit_wallet_payload_sync,
    build_signed_payload_for_wallet_type,
    build_signed_payload_for_wallet_type_sync,
    submit_gasless_with_retry,
    submit_gasless_with_retry_sync,
)
from polymarket._internal.actions.relayer.submit import onchain_nonce_from_submit_error
from polymarket._internal.context import AsyncSecureClientContext, SyncSecureClientContext
from polymarket._internal.directional import (
    directional_event_id_of,
    normalize_directional_condition_id,
)
from polymarket._internal.wallet import WalletType
from polymarket.errors import RequestRejectedError, UnexpectedResponseError, UserInputError
from polymarket.models.clob.relayer import RelayerExecuteResponse
from polymarket.models.collateral_return import (
    CollateralReturnPlanResponse,
    CollateralReturnScope,
    DirectionalCollateralReturnPlanResponse,
)
from polymarket.transactions import GaslessTransactionHandle, SyncGaslessTransactionHandle
from polymarket.types import EvmAddress

# Planning and submit re-validation both recompute wallet state server-side
# and can take well beyond the transport's standard timeout.
_REQUEST_TIMEOUT = httpx.Timeout(connect=5.0, read=120.0, write=10.0, pool=5.0)

_PLAN_PATH = "/v1/collateral-return/plan"
_POSITIONS_PLAN_PATH = "/v1/positions/plan"
_SUBMIT_PATH = "/v1/collateral-return/submit"
_POSITIONS_SUBMIT_PATH = "/v1/positions/plan/submit"
_METADATA = "Collateral return"

_MISSING_API_KEY_MESSAGE = (
    "Collateral return execution requires a Builder API Key or Relayer API Key. "
    "Pass api_key= when constructing the client."
)


async def plan_collateral_return(ctx: AsyncSecureClientContext) -> CollateralReturnPlanResponse:
    _require_supported_wallet_type(ctx.wallet_type)
    data = await ctx.combos.post_json(
        _PLAN_PATH, json={"wallet": str(ctx.wallet)}, timeout=_REQUEST_TIMEOUT
    )
    return CollateralReturnPlanResponse.parse_response(data)


def plan_collateral_return_sync(ctx: SyncSecureClientContext) -> CollateralReturnPlanResponse:
    _require_supported_wallet_type(ctx.wallet_type)
    data = ctx.combos.post_json(
        _PLAN_PATH, json={"wallet": str(ctx.wallet)}, timeout=_REQUEST_TIMEOUT
    )
    return CollateralReturnPlanResponse.parse_response(data)


def build_directional_plan_request(
    *,
    wallet: str,
    scope: CollateralReturnScope,
    max_spend: Decimal | None = None,
    event_id: str | None = None,
) -> dict[str, object]:
    if scope is CollateralReturnScope.DIRECTIONAL:
        return {"wallet": wallet, "operation": "collateral_return", "scope": "directional"}
    # A split is an operation on the directional scope. The plan it returns
    # carries the directional_split scope.
    body: dict[str, object] = {
        "wallet": wallet,
        "operation": "split",
        "scope": "directional",
    }
    if max_spend is not None:
        body["max_pusd_input"] = str(max_spend)
    if event_id is not None:
        # The service keys events by their bytes32 form.
        body["event_id"] = event_id + "000000"
    return body


_MAX_SPEND_LIMIT = Decimal(1_000_000_000)


def _parse_max_spend(max_spend: object) -> Decimal:
    value = coerce_positive_decimal("max_spend", max_spend)
    if value > _MAX_SPEND_LIMIT:
        raise UserInputError(f"max_spend must be at most {_MAX_SPEND_LIMIT}")
    if value != value.quantize(Decimal("0.000001"), rounding=ROUND_DOWN):
        raise UserInputError("max_spend must have at most six decimal places")
    return value


def _parse_directional_plan(
    data: object, scope: CollateralReturnScope
) -> DirectionalCollateralReturnPlanResponse:
    plan = DirectionalCollateralReturnPlanResponse.parse_response(data)
    if plan.scope != scope:
        raise UnexpectedResponseError("Expected a plan matching the requested scope")
    return plan


async def plan_directional_collateral_return(
    ctx: AsyncSecureClientContext,
) -> DirectionalCollateralReturnPlanResponse:
    _require_supported_wallet_type(ctx.wallet_type)
    scope = CollateralReturnScope.DIRECTIONAL
    data = await ctx.combos.post_json(
        _POSITIONS_PLAN_PATH,
        json=build_directional_plan_request(wallet=str(ctx.wallet), scope=scope),
        timeout=_REQUEST_TIMEOUT,
    )
    return _parse_directional_plan(data, scope)


def plan_directional_collateral_return_sync(
    ctx: SyncSecureClientContext,
) -> DirectionalCollateralReturnPlanResponse:
    _require_supported_wallet_type(ctx.wallet_type)
    scope = CollateralReturnScope.DIRECTIONAL
    data = ctx.combos.post_json(
        _POSITIONS_PLAN_PATH,
        json=build_directional_plan_request(wallet=str(ctx.wallet), scope=scope),
        timeout=_REQUEST_TIMEOUT,
    )
    return _parse_directional_plan(data, scope)


def _build_directional_split_plan_request(
    ctx: AsyncSecureClientContext | SyncSecureClientContext,
    *,
    max_spend: object,
    condition_id: str | None,
) -> dict[str, object]:
    budget = _parse_max_spend(max_spend)
    event = (
        None
        if condition_id is None
        else directional_event_id_of(normalize_directional_condition_id(condition_id))
    )
    _require_supported_wallet_type(ctx.wallet_type)
    require_split_signer(ctx)
    return build_directional_plan_request(
        wallet=str(ctx.wallet),
        scope=CollateralReturnScope.DIRECTIONAL_SPLIT,
        max_spend=budget,
        event_id=event,
    )


async def plan_directional_split(
    ctx: AsyncSecureClientContext,
    *,
    max_spend: object,
    condition_id: str | None = None,
) -> DirectionalCollateralReturnPlanResponse:
    body = _build_directional_split_plan_request(
        ctx, max_spend=max_spend, condition_id=condition_id
    )
    data = await ctx.combos.post_json(_POSITIONS_PLAN_PATH, json=body, timeout=_REQUEST_TIMEOUT)
    return _parse_directional_plan(data, CollateralReturnScope.DIRECTIONAL_SPLIT)


def plan_directional_split_sync(
    ctx: SyncSecureClientContext,
    *,
    max_spend: object,
    condition_id: str | None = None,
) -> DirectionalCollateralReturnPlanResponse:
    body = _build_directional_split_plan_request(
        ctx, max_spend=max_spend, condition_id=condition_id
    )
    data = ctx.combos.post_json(_POSITIONS_PLAN_PATH, json=body, timeout=_REQUEST_TIMEOUT)
    return _parse_directional_plan(data, CollateralReturnScope.DIRECTIONAL_SPLIT)


async def execute_collateral_return_plan(
    ctx: AsyncSecureClientContext,
    *,
    plan: CollateralReturnPlanResponse | DirectionalCollateralReturnPlanResponse,
) -> GaslessTransactionHandle:
    submission = _prepare_submission(ctx, plan)
    return await submit_gasless_with_retry(ctx, submit=lambda: _submit_plan(ctx, submission))


def execute_collateral_return_plan_sync(
    ctx: SyncSecureClientContext,
    *,
    plan: CollateralReturnPlanResponse | DirectionalCollateralReturnPlanResponse,
) -> SyncGaslessTransactionHandle:
    submission = _prepare_submission(ctx, plan)
    return submit_gasless_with_retry_sync(ctx, submit=lambda: _submit_plan_sync(ctx, submission))


@dataclass(frozen=True, slots=True)
class _PlanSubmission:
    plan_hash: str
    scope: CollateralReturnScope | None
    calls: list[TransactionCall]
    safe_multisend: str | None


def _prepare_submission(
    ctx: AsyncSecureClientContext | SyncSecureClientContext,
    plan: CollateralReturnPlanResponse | DirectionalCollateralReturnPlanResponse,
) -> _PlanSubmission:
    if ctx.api_key is None:
        raise UserInputError(_MISSING_API_KEY_MESSAGE)
    _require_supported_wallet_type(ctx.wallet_type)
    _require_plan_matches_client(plan, wallet=ctx.wallet, chain_id=ctx.environment_config.chain_id)
    if isinstance(plan, CollateralReturnPlanResponse):
        call = TransactionCall(to=plan.router_call.to, data=plan.router_call.data, value=0)
        return _PlanSubmission(
            plan_hash=plan.plan_hash, scope=None, calls=[call], safe_multisend=None
        )

    if not plan.router_calls:
        raise UserInputError("The plan has no calls to execute")
    router = ctx.environment_config.protocol_v2_router.lower()
    if any(str(call.to).lower() != router for call in plan.router_calls):
        raise UnexpectedResponseError(
            "Every directional plan call must target the configured Router"
        )
    if plan.scope == CollateralReturnScope.DIRECTIONAL_SPLIT:
        require_split_signer(ctx)
    safe_multisend = None
    if ctx.wallet_type == "GNOSIS_SAFE":
        safe_multisend = ctx.environment_config.safe_multisend_call_only
        if safe_multisend is None:
            raise RuntimeError(
                "Directional plans for Safe wallets require a Safe MultiSendCallOnly address "
                "in the environment configuration"
            )
    return _PlanSubmission(
        plan_hash=plan.plan_hash,
        scope=plan.scope,
        calls=[TransactionCall(to=call.to, data=call.data, value=0) for call in plan.router_calls],
        safe_multisend=safe_multisend,
    )


def _submit_path(submission: _PlanSubmission) -> str:
    # Combo plans stay on the collateral return route.
    return _SUBMIT_PATH if submission.scope is None else _POSITIONS_SUBMIT_PATH


def build_collateral_return_submit_request(
    submission: _PlanSubmission, envelope: object
) -> dict[str, object]:
    body: dict[str, object] = {"plan_hash": submission.plan_hash, "envelope": envelope}
    if submission.scope is not None:
        body["scope"] = submission.scope.value
    return body


def _require_supported_wallet_type(wallet_type: WalletType) -> None:
    if wallet_type == "EOA":
        raise UserInputError(
            "Collateral return supports Deposit Wallet, Safe-backed, and proxy-backed "
            "accounts. EOA wallets are not supported."
        )


def _require_plan_matches_client(
    plan: CollateralReturnPlanResponse | DirectionalCollateralReturnPlanResponse,
    *,
    wallet: EvmAddress,
    chain_id: int,
) -> None:
    if str(plan.wallet).lower() != str(wallet).lower():
        raise UserInputError(
            f"Plan wallet {plan.wallet} does not match the authenticated wallet {wallet}"
        )
    if plan.chain_id != chain_id:
        raise UserInputError(
            f"Plan chain id {plan.chain_id} does not match the client chain id {chain_id}"
        )


async def _submit_plan(
    ctx: AsyncSecureClientContext, submission: _PlanSubmission
) -> RelayerExecuteResponse:
    envelope = await build_signed_payload_for_wallet_type(
        ctx,
        calls=submission.calls,
        metadata=_METADATA,
        safe_multisend=submission.safe_multisend,
    )
    try:
        data = await ctx.combos.post_json(
            _submit_path(submission),
            json=build_collateral_return_submit_request(submission, envelope),
            timeout=_REQUEST_TIMEOUT,
        )
    except RequestRejectedError as error:
        nonce = onchain_nonce_from_submit_error(error)
        if nonce is None or ctx.wallet_type != "DEPOSIT_WALLET":
            raise
        envelope = await build_signed_deposit_wallet_payload(
            ctx,
            calls=submission.calls,
            metadata=_METADATA,
            nonce=nonce,
            deadline=_deposit_wallet_deadline(envelope),
        )
        data = await ctx.combos.post_json(
            _submit_path(submission),
            json=build_collateral_return_submit_request(submission, envelope),
            timeout=_REQUEST_TIMEOUT,
        )
    return RelayerExecuteResponse.parse_response(data)


def _submit_plan_sync(
    ctx: SyncSecureClientContext, submission: _PlanSubmission
) -> RelayerExecuteResponse:
    envelope = build_signed_payload_for_wallet_type_sync(
        ctx,
        calls=submission.calls,
        metadata=_METADATA,
        safe_multisend=submission.safe_multisend,
    )
    try:
        data = ctx.combos.post_json(
            _submit_path(submission),
            json=build_collateral_return_submit_request(submission, envelope),
            timeout=_REQUEST_TIMEOUT,
        )
    except RequestRejectedError as error:
        nonce = onchain_nonce_from_submit_error(error)
        if nonce is None or ctx.wallet_type != "DEPOSIT_WALLET":
            raise
        envelope = build_signed_deposit_wallet_payload_sync(
            ctx,
            calls=submission.calls,
            metadata=_METADATA,
            nonce=nonce,
            deadline=_deposit_wallet_deadline(envelope),
        )
        data = ctx.combos.post_json(
            _submit_path(submission),
            json=build_collateral_return_submit_request(submission, envelope),
            timeout=_REQUEST_TIMEOUT,
        )
    return RelayerExecuteResponse.parse_response(data)


def _deposit_wallet_deadline(envelope: Mapping[str, object]) -> str:
    # A re-signed batch keeps the original deadline.
    params = envelope["depositWalletParams"]
    if not isinstance(params, Mapping):
        raise RuntimeError("Expected deposit wallet parameters")
    return str(cast(Mapping[str, object], params)["deadline"])


__all__ = [
    "build_directional_plan_request",
    "execute_collateral_return_plan",
    "execute_collateral_return_plan_sync",
    "plan_collateral_return",
    "plan_collateral_return_sync",
    "plan_directional_collateral_return",
    "plan_directional_collateral_return_sync",
    "plan_directional_split",
    "plan_directional_split_sync",
]

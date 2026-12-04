from __future__ import annotations

from decimal import Decimal
from typing import Literal, cast

import httpx

from polymarket._internal.actions.relayer.calls import TransactionCall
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
from polymarket._internal.wallet import WalletType
from polymarket.errors import RequestRejectedError, UserInputError
from polymarket.models.clob.relayer import RelayerExecuteResponse
from polymarket.models.collateral_return import (
    CollateralReturnPlanResponse,
    CollateralReturnScope,
    DirectionalCollateralReturnPlanResponse,
    DirectionalSplitPlanResponse,
)
from polymarket.transactions import GaslessTransactionHandle, SyncGaslessTransactionHandle
from polymarket.types import EvmAddress

# Planning and submit re-validation both recompute wallet state server-side
# and can take well beyond the transport's standard timeout.
_REQUEST_TIMEOUT = httpx.Timeout(connect=5.0, read=120.0, write=10.0, pool=5.0)

_PLAN_PATH = "/v1/collateral-return/plan"
_SUBMIT_PATH = "/v1/collateral-return/submit"
_METADATA = "Collateral return"

_MISSING_API_KEY_MESSAGE = (
    "Collateral return execution requires a Builder API Key or Relayer API Key. "
    "Pass api_key= when constructing the client."
)


def build_collateral_return_plan_request(
    *,
    wallet: str,
    scope: CollateralReturnScope | None = None,
    max_pusd_input: Decimal | None = None,
    event_id: str | None = None,
) -> dict[str, object]:
    if scope not in (None, "combos", "directional", "directional_split"):
        raise UserInputError("Unknown collateral return scope")
    body: dict[str, object] = {"wallet": wallet}
    if scope is not None:
        body["scope"] = scope
    if scope != "directional_split":
        if max_pusd_input is not None or event_id is not None:
            raise UserInputError("max_pusd_input and event_id require scope='directional_split'")
        return body
    body["max_pusd_input"] = _format_split_budget(max_pusd_input)
    if event_id is not None:
        from polymarket.directional import normalize_directional_event_id

        body["event_id"] = normalize_directional_event_id(event_id) + "000000"
    return body


def _format_split_budget(amount: Decimal | None) -> str:
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
        raise UserInputError("max_pusd_input must be a positive finite Decimal")
    _, raw_digits, exponent = amount.as_tuple()
    if not isinstance(exponent, int):
        raise UserInputError("max_pusd_input must be finite")
    digits = list(raw_digits)
    while digits and digits[-1] == 0:
        digits.pop()
        exponent += 1
    if exponent < -6 or len(digits) + exponent + 6 > 78:
        raise UserInputError("max_pusd_input must fit uint256 with at most six decimal places")
    units = int("".join(map(str, digits))) * 10 ** (exponent + 6)
    if units >= 1 << 256:
        raise UserInputError("max_pusd_input exceeds the uint256 range")
    whole, fraction = divmod(units, 1_000_000)
    return str(whole) + ("." + f"{fraction:06d}".rstrip("0") if fraction else "")


def _parse_plan(
    data: object, scope: CollateralReturnScope | None
) -> (
    CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse
):
    if scope in (None, "combos"):
        return CollateralReturnPlanResponse.parse_response(data)
    plan = (
        DirectionalSplitPlanResponse.parse_response(data)
        if scope == "directional_split"
        else DirectionalCollateralReturnPlanResponse.parse_response(data)
    )
    if plan.scope != scope:
        from polymarket.errors import UnexpectedResponseError

        raise UnexpectedResponseError("Expected a plan matching the requested scope")
    return plan


async def plan_collateral_return(
    ctx: AsyncSecureClientContext,
    *,
    scope: CollateralReturnScope | None = None,
    max_pusd_input: Decimal | None = None,
    event_id: str | None = None,
) -> (
    CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse
):
    body = build_collateral_return_plan_request(
        wallet=str(ctx.wallet), scope=scope, max_pusd_input=max_pusd_input, event_id=event_id
    )
    _require_supported_wallet_type(ctx.wallet_type)
    data = await ctx.combos.post_json(_PLAN_PATH, json=body, timeout=_REQUEST_TIMEOUT)
    return _parse_plan(data, scope)


def plan_collateral_return_sync(
    ctx: SyncSecureClientContext,
    *,
    scope: CollateralReturnScope | None = None,
    max_pusd_input: Decimal | None = None,
    event_id: str | None = None,
) -> (
    CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse
):
    body = build_collateral_return_plan_request(
        wallet=str(ctx.wallet), scope=scope, max_pusd_input=max_pusd_input, event_id=event_id
    )
    _require_supported_wallet_type(ctx.wallet_type)
    data = ctx.combos.post_json(_PLAN_PATH, json=body, timeout=_REQUEST_TIMEOUT)
    return _parse_plan(data, scope)


async def plan_split(
    ctx: AsyncSecureClientContext,
    *,
    max_pusd_input: Decimal,
    event_id: str | None = None,
    scope: Literal["directional_split"] = "directional_split",
) -> DirectionalSplitPlanResponse:
    if scope != "directional_split":
        raise UserInputError("plan_split requires scope='directional_split'")
    plan = await plan_collateral_return(
        ctx, scope=scope, max_pusd_input=max_pusd_input, event_id=event_id
    )
    if not isinstance(plan, DirectionalSplitPlanResponse):
        raise RuntimeError("Expected a directional split plan")
    return plan


def plan_split_sync(
    ctx: SyncSecureClientContext,
    *,
    max_pusd_input: Decimal,
    event_id: str | None = None,
    scope: Literal["directional_split"] = "directional_split",
) -> DirectionalSplitPlanResponse:
    if scope != "directional_split":
        raise UserInputError("plan_split requires scope='directional_split'")
    plan = plan_collateral_return_sync(
        ctx, scope=scope, max_pusd_input=max_pusd_input, event_id=event_id
    )
    if not isinstance(plan, DirectionalSplitPlanResponse):
        raise RuntimeError("Expected a directional split plan")
    return plan


async def execute_collateral_return_plan(
    ctx: AsyncSecureClientContext,
    *,
    plan: CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse,
) -> GaslessTransactionHandle:
    if ctx.api_key is None:
        raise UserInputError(_MISSING_API_KEY_MESSAGE)
    _require_supported_wallet_type(ctx.wallet_type)
    calls = _validate_execution_plan(ctx, plan)
    return await submit_gasless_with_retry(
        ctx, submit=lambda: _submit_plan(ctx, plan=plan, calls=calls)
    )


def execute_collateral_return_plan_sync(
    ctx: SyncSecureClientContext,
    *,
    plan: CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse,
) -> SyncGaslessTransactionHandle:
    if ctx.api_key is None:
        raise UserInputError(_MISSING_API_KEY_MESSAGE)
    _require_supported_wallet_type(ctx.wallet_type)
    calls = _validate_execution_plan(ctx, plan)
    return submit_gasless_with_retry_sync(
        ctx, submit=lambda: _submit_plan_sync(ctx, plan=plan, calls=calls)
    )


def _require_supported_wallet_type(wallet_type: WalletType) -> None:
    if wallet_type == "EOA":
        raise UserInputError(
            "Collateral return supports Deposit Wallet, Safe-backed, and proxy-backed "
            "accounts. EOA wallets are not supported."
        )


def _require_plan_matches_client(
    plan: CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse,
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


def _validate_execution_plan(
    ctx: AsyncSecureClientContext | SyncSecureClientContext,
    plan: CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse,
) -> list[TransactionCall]:
    _require_plan_matches_client(plan, wallet=ctx.wallet, chain_id=ctx.environment_config.chain_id)
    if plan.scope not in (None, "combos", "directional", "directional_split"):
        raise UserInputError("Unknown collateral return plan scope")
    if isinstance(plan, (DirectionalCollateralReturnPlanResponse, DirectionalSplitPlanResponse)):
        if plan.scope not in ("directional", "directional_split"):
            raise UserInputError("Expected a directional plan scope")
        calls = [TransactionCall(to=c.to, data=c.data, value=0) for c in plan.router_calls]
        if any(
            str(c.to).lower() != ctx.environment_config.protocol_v2_router.lower() for c in calls
        ):
            raise UserInputError("Every directional plan call must target the configured Router")
        if plan.scope == "directional_split" and ctx.signer_type != "OWNER":
            raise UserInputError("Directional split plans require an owner signer")
        if (
            ctx.wallet_type == "GNOSIS_SAFE"
            and len(calls) > 1
            and not ctx.environment_config.safe_multisend_call_only
        ):
            raise UserInputError(
                "This environment has no Safe MultiSendCallOnly address configured"
            )
    else:
        if plan.scope not in (None, "combos"):
            raise UserInputError("Expected a Combo plan scope")
        calls = [TransactionCall(to=plan.router_call.to, data=plan.router_call.data, value=0)]
    if not calls:
        raise UserInputError("The collateral return plan has no calls to execute")
    return calls


def _envelope_options(
    ctx: AsyncSecureClientContext | SyncSecureClientContext,
    plan: CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse,
) -> tuple[str | None, int | None]:
    if isinstance(plan, (DirectionalCollateralReturnPlanResponse, DirectionalSplitPlanResponse)):
        return ctx.environment_config.safe_multisend_call_only, 9_600_000
    return None, None


def build_collateral_return_submit_request(
    plan: CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse,
    envelope: dict[str, object],
) -> dict[str, object]:
    return {
        "plan_hash": str(plan.plan_hash),
        "envelope": envelope,
        **({"scope": plan.scope} if plan.scope is not None else {}),
    }


async def _submit_plan(
    ctx: AsyncSecureClientContext,
    *,
    plan: CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse,
    calls: list[TransactionCall],
) -> RelayerExecuteResponse:
    multisend, gas_limit = _envelope_options(ctx, plan)
    envelope = await build_signed_payload_for_wallet_type(
        ctx,
        calls=calls,
        metadata=_METADATA,
        safe_multisend=multisend,
        max_proxy_gas_limit=gas_limit,
    )
    try:
        data = await ctx.combos.post_json(
            _SUBMIT_PATH,
            json=build_collateral_return_submit_request(plan, envelope),
            timeout=_REQUEST_TIMEOUT,
        )
    except RequestRejectedError as error:
        nonce = onchain_nonce_from_submit_error(error)
        if nonce is None or ctx.wallet_type != "DEPOSIT_WALLET":
            raise
        params = envelope["depositWalletParams"]
        if not isinstance(params, dict):
            raise RuntimeError("Expected deposit wallet parameters") from error
        envelope = await build_signed_deposit_wallet_payload(
            ctx,
            calls=calls,
            metadata=_METADATA,
            nonce=nonce,
            deadline=str(cast(dict[str, object], params)["deadline"]),
        )
        data = await ctx.combos.post_json(
            _SUBMIT_PATH,
            json=build_collateral_return_submit_request(plan, envelope),
            timeout=_REQUEST_TIMEOUT,
        )
    return RelayerExecuteResponse.parse_response(data)


def _submit_plan_sync(
    ctx: SyncSecureClientContext,
    *,
    plan: CollateralReturnPlanResponse
    | DirectionalCollateralReturnPlanResponse
    | DirectionalSplitPlanResponse,
    calls: list[TransactionCall],
) -> RelayerExecuteResponse:
    multisend, gas_limit = _envelope_options(ctx, plan)
    envelope = build_signed_payload_for_wallet_type_sync(
        ctx,
        calls=calls,
        metadata=_METADATA,
        safe_multisend=multisend,
        max_proxy_gas_limit=gas_limit,
    )
    try:
        data = ctx.combos.post_json(
            _SUBMIT_PATH,
            json=build_collateral_return_submit_request(plan, envelope),
            timeout=_REQUEST_TIMEOUT,
        )
    except RequestRejectedError as error:
        nonce = onchain_nonce_from_submit_error(error)
        if nonce is None or ctx.wallet_type != "DEPOSIT_WALLET":
            raise
        params = envelope["depositWalletParams"]
        if not isinstance(params, dict):
            raise RuntimeError("Expected deposit wallet parameters") from error
        envelope = build_signed_deposit_wallet_payload_sync(
            ctx,
            calls=calls,
            metadata=_METADATA,
            nonce=nonce,
            deadline=str(cast(dict[str, object], params)["deadline"]),
        )
        data = ctx.combos.post_json(
            _SUBMIT_PATH,
            json=build_collateral_return_submit_request(plan, envelope),
            timeout=_REQUEST_TIMEOUT,
        )
    return RelayerExecuteResponse.parse_response(data)


def _require_split_plan(plan: object) -> DirectionalSplitPlanResponse:
    if not isinstance(plan, DirectionalSplitPlanResponse):
        raise UserInputError("execute_split_plan requires scope='directional_split'")
    return plan


async def execute_split_plan(
    ctx: AsyncSecureClientContext,
    *,
    plan: DirectionalSplitPlanResponse,
) -> GaslessTransactionHandle:
    return await execute_collateral_return_plan(ctx, plan=_require_split_plan(plan))


def execute_split_plan_sync(
    ctx: SyncSecureClientContext,
    *,
    plan: DirectionalSplitPlanResponse,
) -> SyncGaslessTransactionHandle:
    return execute_collateral_return_plan_sync(ctx, plan=_require_split_plan(plan))


__all__ = [
    "execute_split_plan",
    "execute_split_plan_sync",
    "plan_split",
    "plan_split_sync",
    "execute_collateral_return_plan",
    "execute_collateral_return_plan_sync",
    "plan_collateral_return",
    "plan_collateral_return_sync",
]

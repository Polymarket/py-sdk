from __future__ import annotations

import re
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import Field, field_validator

from polymarket.models._validators import (
    parse_decimal_string,
    parse_e6_decimal_string,
)
from polymarket.models.base import BaseModel
from polymarket.models.types import (
    ComboConditionId,
    ConditionId,
    DirectionalEventId,
    EventId,
    PositionId,
    validate_optional_combo_condition_id,
)
from polymarket.types import EvmAddress, HexString


class CollateralReturnOperationKind(StrEnum):
    """Known operation kinds in a collateral return plan.

    Plans may include kinds not listed here; ``CollateralReturnOperation.kind``
    falls back to a plain string for unknown kinds so newer plans keep parsing.
    """

    SPLIT = "split"
    MERGE = "merge"
    REDEEM = "redeem"
    SPLIT_ON_CONDITION = "split_on_condition"
    MERGE_ON_CONDITION = "merge_on_condition"
    SPLIT_ON_EVENT = "split_on_event"
    MERGE_ON_EVENT = "merge_on_event"
    CONVERT_ON_EVENT = "convert_on_event"
    EXTRACT = "extract"
    INJECT = "inject"
    CONVERT_TO_YES_BASKET = "convert_to_yes_basket"
    MERGE_FROM_YES_BASKET = "merge_from_yes_basket"
    COMPRESS = "compress"
    MERGE_DIRECTIONAL = "merge_directional"
    HORIZONTAL_MERGE = "horizontal_merge"
    SPLIT_DIRECTIONAL = "split_directional"


class CollateralReturnOperation(BaseModel):
    """One position operation a collateral return plan performs."""

    kind: CollateralReturnOperationKind | str
    condition_id: ComboConditionId | None = None
    # On-chain neg-risk event id (0x-prefixed bytes32), not the numeric Gamma
    # event id that ``EventId`` carries elsewhere in the SDK.
    event_id: EventId | None = None
    position_id: PositionId | None = None
    condition_index: int = 0
    amount: Decimal

    _parse_amount = field_validator("amount", mode="before")(parse_e6_decimal_string)

    @field_validator("kind", mode="before")
    @classmethod
    def _coerce_known_kind(cls, value: object) -> object:
        if isinstance(value, str):
            try:
                return CollateralReturnOperationKind(value)
            except ValueError:
                return value
        return value

    @field_validator("condition_id", mode="before")
    @classmethod
    def _validate_condition_id(cls, value: object) -> ComboConditionId | None:
        return validate_optional_combo_condition_id(value)


class CollateralReturnPositionAmount(BaseModel):
    """A position and the amount of it a plan touches."""

    position_id: PositionId
    amount: Decimal

    _parse_amount = field_validator("amount", mode="before")(parse_e6_decimal_string)


class CollateralReturnPositionSummary(BaseModel):
    """Net position impact of executing a collateral return plan."""

    consumed: tuple[CollateralReturnPositionAmount, ...] = ()
    created: tuple[CollateralReturnPositionAmount, ...] = ()


class CollateralReturnRouterCall(BaseModel):
    """The exact on-chain call that executes a collateral return plan."""

    to: EvmAddress
    data: HexString


class _CollateralReturnPlanFields(BaseModel):
    """An executable plan that returns redundant position value as collateral.

    The plan is an inspectable artifact: review ``net_pusd_out`` and
    ``position_summary`` before executing it with
    ``execute_collateral_return_plan``. Execution submits ``router_call``
    exactly as planned; nothing is recomputed client-side.

    When ``truncated`` is True the plan covers only one executable chunk.
    Execute it, wait for the transaction to confirm, then request a fresh plan
    for the remainder.
    """

    plan_hash: HexString
    chain_id: int
    wallet: EvmAddress
    block_number: int
    starting_pusd: Decimal
    net_pusd_out: Decimal
    final_pusd: Decimal
    operation_count: int
    truncated: bool
    estimated_cost: float
    required_pusd_input: Decimal
    required_positions: tuple[CollateralReturnPositionAmount, ...]
    # Tolerate older service builds that predate the summary field.
    position_summary: CollateralReturnPositionSummary = Field(
        default_factory=CollateralReturnPositionSummary
    )
    candidate_position_ids: tuple[PositionId, ...]

    _parse_decimal_fields = field_validator(
        "starting_pusd",
        "net_pusd_out",
        "final_pusd",
        "required_pusd_input",
        mode="before",
    )(parse_decimal_string)


CollateralReturnScope = Literal["combos", "directional", "directional_split"]


class DirectionalCollateralReturnScope(StrEnum):
    """The directional inventory workflow represented by a returned plan."""

    DIRECTIONAL = "directional"
    DIRECTIONAL_SPLIT = "directional_split"


class CollateralReturnPlanResponse(_CollateralReturnPlanFields):
    """An inspectable collateral-return plan with one exact execution call."""

    scope: Literal["combos"] | None = None
    operations: tuple[CollateralReturnOperation, ...]
    router_call: CollateralReturnRouterCall


class DirectionalCollateralReturnOperation(BaseModel):
    """One directional inventory operation and its collateral movement."""

    kind: CollateralReturnOperationKind | str
    event_id: DirectionalEventId
    condition_id: ConditionId | None = None
    low_line: int | None = Field(default=None, gt=0)
    high_line: int | None = Field(default=None, gt=0)
    outcome: Literal[0, 1] | None = None
    amount: Decimal
    pusd_out: Decimal
    pusd_in: Decimal | None = None

    _parse_amounts = field_validator("amount", "pusd_out", "pusd_in", mode="before")(
        parse_e6_decimal_string
    )

    @field_validator("kind", mode="before")
    @classmethod
    def _coerce_known_kind(cls, value: object) -> object:
        if isinstance(value, str):
            try:
                return CollateralReturnOperationKind(value)
            except ValueError:
                return value
        return value

    @field_validator("event_id", mode="before")
    @classmethod
    def _normalize_event(cls, value: object) -> DirectionalEventId:
        from polymarket.directional import normalize_directional_event_id
        from polymarket.errors import UserInputError

        if not isinstance(value, str):
            raise ValueError("Expected a directional event ID")
        try:
            return normalize_directional_event_id(value)
        except UserInputError as error:
            raise ValueError(str(error)) from error

    @field_validator("condition_id", mode="before")
    @classmethod
    def _normalize_condition(cls, value: object) -> ConditionId | None:
        from polymarket.directional import normalize_directional_condition_id
        from polymarket.errors import UserInputError

        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("Expected a directional condition ID")
        try:
            return ConditionId(normalize_directional_condition_id(value))
        except UserInputError as error:
            raise ValueError(str(error)) from error


class _DirectionalPlanFields(_CollateralReturnPlanFields):
    """Directional operations and their exact, ordered execution calls.

    Inspect the collateral and position impact before execution. Empty plans may
    be returned when there is no eligible inventory; they cannot be executed.
    Unknown operation kinds remain inspectable and execution uses the ordered
    calls without recomputing or interpreting those operations.
    """

    operations: tuple[DirectionalCollateralReturnOperation, ...]
    router_calls: tuple[CollateralReturnRouterCall, ...]

    @field_validator("router_calls")
    @classmethod
    def _validate_router_calls(
        cls, calls: tuple[CollateralReturnRouterCall, ...]
    ) -> tuple[CollateralReturnRouterCall, ...]:
        for call in calls:
            if re.fullmatch(r"0x[0-9a-fA-F]{40}", str(call.to)) is None:
                raise ValueError("Expected a 20-byte Router address")
            if re.fullmatch(r"0x(?:[0-9a-fA-F]{2})*", call.data) is None:
                raise ValueError("Expected hexadecimal Router calldata")
        return calls

    @field_validator("wallet")
    @classmethod
    def _validate_wallet(cls, value: EvmAddress) -> EvmAddress:
        if re.fullmatch(r"0x[0-9a-fA-F]{40}", str(value)) is None:
            raise ValueError("Expected a wallet address")
        return value

    @field_validator("plan_hash")
    @classmethod
    def _validate_plan_hash(cls, value: HexString) -> HexString:
        if re.fullmatch(r"0x(?:[0-9a-fA-F]{2})*", value) is None:
            raise ValueError("Expected a hexadecimal plan hash")
        return value


class DirectionalCollateralReturnPlanResponse(_DirectionalPlanFields):
    """A directional collateral-return plan with exact ordered execution calls."""

    scope: Literal[DirectionalCollateralReturnScope.DIRECTIONAL]


class DirectionalSplitPlanResponse(_DirectionalPlanFields):
    """A directional split plan that spends collateral within the requested budget."""

    scope: Literal[DirectionalCollateralReturnScope.DIRECTIONAL_SPLIT]


__all__ = [
    "CollateralReturnScope",
    "DirectionalCollateralReturnScope",
    "DirectionalCollateralReturnOperation",
    "DirectionalCollateralReturnPlanResponse",
    "DirectionalSplitPlanResponse",
    "CollateralReturnOperation",
    "CollateralReturnOperationKind",
    "CollateralReturnPlanResponse",
    "CollateralReturnPositionAmount",
    "CollateralReturnPositionSummary",
    "CollateralReturnRouterCall",
]

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import Field, field_validator

from polymarket.models._directional import parse_directional_event_id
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
from polymarket.types import EvmAddress, HexString, TransactionHash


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
    MERGE_DIRECTIONAL = "merge_directional"
    HORIZONTAL_MERGE = "horizontal_merge"
    SPLIT_DIRECTIONAL = "split_directional"
    COMPRESS = "compress"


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


class CollateralReturnPlanResponse(BaseModel):
    """An executable plan that returns redundant position value as collateral.

    The plan is an inspectable artifact: review ``net_pusd_out`` and
    ``position_summary`` before executing it with
    ``execute_plan``. Execution submits ``router_call``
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
    operations: tuple[CollateralReturnOperation, ...]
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
    router_call: CollateralReturnRouterCall

    _parse_decimal_fields = field_validator(
        "starting_pusd",
        "net_pusd_out",
        "final_pusd",
        "required_pusd_input",
        mode="before",
    )(parse_decimal_string)


class DirectionalPlanKind(StrEnum):
    """What a directional plan does."""

    RETURN = "directional"
    """Return collateral from directional positions."""
    SPLIT = "directional_split"
    """Spend pUSD and bucket positions to rebuild threshold positions."""


class DirectionalMergeSource(BaseModel):
    """The earlier directional merge that a split operation restores.

    The planner infers this from the wallet's history: it attributes each split
    to the newest earlier merges on the same event and pair of lines.
    """

    transaction_hash: TransactionHash
    """Transaction of the original merge."""
    log_index: int
    """Log index of the merge in that transaction."""
    original_amount: Decimal
    """Size of the original merge."""
    outstanding_amount: Decimal
    """Part of the merge that was not yet restored when the plan was made."""

    _parse_amounts = field_validator("original_amount", "outstanding_amount", mode="before")(
        parse_e6_decimal_string
    )


class DirectionalCollateralReturnOperation(BaseModel):
    """One directional operation and its collateral movement."""

    kind: CollateralReturnOperationKind | str
    event_id: DirectionalEventId
    condition_id: ConditionId | None = None
    low_line: int | None = None
    high_line: int | None = None
    outcome: Literal[0, 1] | None = None
    """Outcome index for single-condition operations: 0 is YES or ABOVE."""
    amount: Decimal
    pusd_out: Decimal
    pusd_in: Decimal | None = None
    source_merge: DirectionalMergeSource | None = None
    """The earlier merge this split restores, when it restores one."""

    _parse_amounts = field_validator("amount", "pusd_out", "pusd_in", mode="before")(
        parse_e6_decimal_string
    )

    @field_validator("kind", mode="before")
    @classmethod
    def _coerce_known_kind(cls, value: object) -> object:
        try:
            return CollateralReturnOperationKind(value)
        except ValueError:
            return value

    @field_validator("event_id", mode="before")
    @classmethod
    def _normalize_event_id(cls, value: object) -> DirectionalEventId:
        if not isinstance(value, str):
            raise ValueError("Expected a directional event ID")
        return DirectionalEventId(parse_directional_event_id(value))


class DirectionalCollateralReturnPlanResponse(BaseModel):
    """An executable directional plan with ordered calls.

    Review ``operations``, ``net_pusd_out`` and ``position_summary`` before
    executing it with ``execute_plan``, which signs every call
    in ``router_calls`` as one wallet transaction. A plan without calls has
    nothing to execute. When ``truncated`` is True, execute the plan and wait
    for it to confirm before requesting the next one.
    """

    plan_hash: HexString
    chain_id: int
    wallet: EvmAddress
    kind: DirectionalPlanKind = Field(validation_alias="scope")
    """Whether the plan returns collateral or splits."""
    block_number: int
    starting_pusd: Decimal
    net_pusd_out: Decimal
    """Net pUSD the plan returns. Negative for a split plan, which spends pUSD."""
    final_pusd: Decimal
    operations: tuple[DirectionalCollateralReturnOperation, ...]
    operation_count: int
    truncated: bool
    estimated_cost: float
    required_pusd_input: Decimal
    required_positions: tuple[CollateralReturnPositionAmount, ...]
    position_summary: CollateralReturnPositionSummary
    candidate_position_ids: tuple[PositionId, ...]
    router_calls: tuple[CollateralReturnRouterCall, ...]

    _parse_decimal_fields = field_validator(
        "starting_pusd",
        "net_pusd_out",
        "final_pusd",
        "required_pusd_input",
        mode="before",
    )(parse_decimal_string)


__all__ = [
    "DirectionalPlanKind",
    "DirectionalCollateralReturnOperation",
    "DirectionalCollateralReturnPlanResponse",
    "CollateralReturnOperation",
    "CollateralReturnOperationKind",
    "CollateralReturnPlanResponse",
    "CollateralReturnPositionAmount",
    "CollateralReturnPositionSummary",
    "CollateralReturnRouterCall",
]

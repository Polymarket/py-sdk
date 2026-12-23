"""Perps order and fill models."""

from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
from enum import StrEnum
from typing import Annotated, Any, Literal, TypeAlias, cast

from pydantic import AliasChoices, Field, field_validator, model_validator

from polymarket.models.base import BaseModel
from polymarket.models.perps._validators import (
    _coerce_decimalish,  # pyright: ignore[reportPrivateUsage]
    _parse_auto_cancel_deadline,  # pyright: ignore[reportPrivateUsage]
    _parse_tx_hash,  # pyright: ignore[reportPrivateUsage]
    _require_epoch_ms,  # pyright: ignore[reportPrivateUsage]
    parse_uint64,
)
from polymarket.models.perps.builders import PerpsBuilderAttribution
from polymarket.models.perps.chases import PerpsChaseId
from polymarket.models.perps.types import (
    PerpsInstrumentId,
    PerpsOrderId,
    PerpsOrderStatus,
    PerpsSide,
    PerpsTimeInForce,
    PerpsTpSlKind,
    PerpsTpSlScope,
    PerpsTradeId,
)
from polymarket.models.types import OrderSide

_DEFAULT_ACK_ERROR = "Perps command was rejected."


class PerpsCancelOrderErrorCode(StrEnum):
    """Stable rejection identifiers for Perps order cancellations."""

    ORDER_UNKNOWN = "order_unknown"
    ORDER_NOT_IN_ORDERBOOK = "order_not_in_orderbook"
    ORDER_IN_FLIGHT = "order_in_flight"
    ORDER_NOT_PENDING_ENGINE = "order_not_pending_engine"
    ORDER_NOT_FOUND = "order_not_found"


def _side_from_buy(value: object) -> OrderSide:
    if value is True:
        return "BUY"
    if value is False:
        return "SELL"
    msg = f"expected buy flag to be a bool, got {type(value).__name__}"
    raise ValueError(msg)


class PerpsTpSlOrderFields(BaseModel):
    """Take-profit/stop-loss metadata attached to a trigger order."""

    kind: PerpsTpSlKind
    scope: PerpsTpSlScope
    trigger_price: Decimal = Field(validation_alias="trp")
    parent_order_id: PerpsOrderId | None = Field(default=None, validation_alias="parent_oid")
    armed_quantity: Decimal | None = Field(default=None, validation_alias="armed_qty")
    slippage_bps: int | None = Field(default=None, validation_alias="slip_bps")

    trailing_bps: int | None = Field(default=None, validation_alias="trail_bps")
    activation_price: Decimal | None = Field(default=None, validation_alias="act")
    trailing_anchor: Decimal | None = Field(default=None, validation_alias="trail_anchor")
    trailing_active: bool | None = Field(default=None, validation_alias="trail_active")

    @field_validator(
        "trigger_price", "armed_quantity", "activation_price", "trailing_anchor", mode="before"
    )
    @classmethod
    def _parse_decimals(cls, value: object) -> object:
        return _coerce_decimalish(value)


class PerpsOrder(BaseModel):
    """One Perps order."""

    @field_validator("id", mode="before")
    @classmethod
    def _id(cls, value: object) -> object:
        return None if value is None else parse_uint64(value)

    id: PerpsOrderId = Field(validation_alias=AliasChoices("order_id", "oid"))
    instrument_id: PerpsInstrumentId = Field(validation_alias=AliasChoices("instrument_id", "iid"))
    side: OrderSide = Field(validation_alias="buy")
    price: Decimal = Field(validation_alias=AliasChoices("price", "p"))
    quantity: Decimal = Field(validation_alias=AliasChoices("quantity", "qty"))
    time_in_force: PerpsTimeInForce = Field(validation_alias="tif")
    post_only: bool = Field(validation_alias=AliasChoices("post_only", "po"))
    reduce_only: bool = Field(validation_alias="ro")
    status: PerpsOrderStatus
    resting_quantity: Decimal = Field(validation_alias=AliasChoices("resting_quantity", "rest"))
    filled_quantity: Decimal = Field(validation_alias=AliasChoices("filled_quantity", "fill"))
    created_at: datetime = Field(validation_alias=AliasChoices("created_timestamp", "cts"))
    updated_at: datetime = Field(validation_alias=AliasChoices("updated_timestamp", "uts"))
    client_order_id: str | None = Field(
        default=None, validation_alias=AliasChoices("client_order_id", "coid")
    )
    chase_id: PerpsChaseId | None = Field(
        default=None, validation_alias="chid", gt=0, le=2**53 - 1, strict=True
    )
    tp_sl: PerpsTpSlOrderFields | None = Field(default=None, validation_alias="tpsl")
    builder: PerpsBuilderAttribution | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        wire = cast("dict[str, Any]", data)
        if "buy" not in wire:
            return wire
        normalized = dict(wire)
        normalized["buy"] = _side_from_buy(normalized["buy"])
        return normalized

    @field_validator("price", "quantity", "resting_quantity", "filled_quantity", mode="before")
    @classmethod
    def _parse_decimals(cls, value: object) -> object:
        return _coerce_decimalish(value)

    @field_validator("created_at", "updated_at", mode="before")
    @classmethod
    def _parse_timestamps(cls, value: object) -> object:
        return _require_epoch_ms(value)


PerpsLiquidationMethod: TypeAlias = Literal["market", "backstop"]


class PerpsLiquidationDetails(BaseModel):
    """Liquidation command context, distinct from the fill's accounting price."""

    liquidated_user: str | None = None
    mark: Decimal
    method: PerpsLiquidationMethod

    @field_validator("mark", mode="before")
    @classmethod
    def _parse_mark(cls, value: object) -> object:
        return _coerce_decimalish(value)


class PerpsFill(BaseModel):
    """One fill on a Perps order for the account."""

    @field_validator("trade_id", "order_id", mode="before")
    @classmethod
    def _id(cls, value: object) -> object:
        return None if value is None else parse_uint64(value)

    trade_id: PerpsTradeId = Field(validation_alias=AliasChoices("trade_id", "tid"))
    order_id: PerpsOrderId = Field(validation_alias=AliasChoices("order_id", "oid"))
    instrument_id: PerpsInstrumentId = Field(validation_alias=AliasChoices("instrument_id", "iid"))
    side: PerpsSide
    price: Decimal = Field(validation_alias=AliasChoices("price", "p"))
    quantity: Decimal = Field(validation_alias=AliasChoices("quantity", "qty"))
    taker: bool
    fee: Decimal
    builder_fee: Decimal = Decimal(0)
    total_fee: Decimal = Decimal(0)
    builder: PerpsBuilderAttribution | None = None
    fee_asset: str = Field(validation_alias=AliasChoices("fee_asset", "fea"))
    previous_size: Decimal = Field(validation_alias=AliasChoices("previous_size", "psz"))
    previous_entry_price: Decimal = Field(
        validation_alias=AliasChoices("previous_entry_price", "pep")
    )
    pnl: Decimal
    settlement: bool = False
    """Whether this fill closes a position at instrument settlement; false on older responses."""
    liquidation: bool = Field(validation_alias=AliasChoices("liquidation", "liq"))
    adl: bool = Field(strict=True)
    """Whether this fill came from auto-deleveraging."""
    liquidation_details: PerpsLiquidationDetails | None = None
    """Present for backstop liquidations; ordinary order-book liquidations omit it."""
    timestamp: datetime = Field(validation_alias=AliasChoices("timestamp", "ts"))
    hash: str | None = None
    client_order_id: str | None = Field(default=None, validation_alias="coid")

    @model_validator(mode="before")
    @classmethod
    def _fees(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        data = dict(cast(dict[str, Any], value))
        if "total_fee" not in data and "fee" in data:
            try:
                fee = Decimal(str(_coerce_decimalish(data["fee"])))
                builder_fee = Decimal(str(_coerce_decimalish(data.get("builder_fee", "0"))))
            except InvalidOperation as error:
                raise ValueError("Invalid fill fee decimal") from error
            if not fee.is_finite() or not builder_fee.is_finite():
                raise ValueError("Fill fees must be finite")
            with localcontext() as context:
                context.prec = max(
                    28,
                    len(fee.as_tuple().digits)
                    + len(builder_fee.as_tuple().digits)
                    + abs(int(fee.as_tuple().exponent) - int(builder_fee.as_tuple().exponent))
                    + 2,
                )
                data["total_fee"] = fee + builder_fee
        return data

    @field_validator(
        "price",
        "quantity",
        "fee",
        "builder_fee",
        "total_fee",
        "previous_size",
        "previous_entry_price",
        "pnl",
        mode="before",
    )
    @classmethod
    def _parse_decimals(cls, value: object) -> object:
        return _coerce_decimalish(value)

    @field_validator("timestamp", mode="before")
    @classmethod
    def _parse_timestamp(cls, value: object) -> object:
        return _require_epoch_ms(value)

    @field_validator("hash", mode="before")
    @classmethod
    def _normalize_hash(cls, value: object) -> object:
        return _parse_tx_hash(value)


def _default_ack_error(data: object) -> object:
    if not isinstance(data, dict):
        return data
    wire = cast("dict[str, Any]", data)
    if wire.get("status") == "err" and not wire.get("error"):
        normalized = dict(wire)
        normalized["error"] = _DEFAULT_ACK_ERROR
        return normalized
    return wire


class PerpsPostOrderAck(BaseModel):
    """Acknowledgement for one posted Perps order."""

    @field_validator("order_id", mode="before")
    @classmethod
    def _id(cls, value: object) -> object:
        return None if value is None else parse_uint64(value)

    status: Literal["ok", "err", "unknown"]
    order_id: PerpsOrderId | None = Field(default=None, validation_alias="oid")
    client_order_id: str | None = Field(default=None, validation_alias="coid")
    error: str | None = None
    builder: PerpsBuilderAttribution | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: object) -> object:
        return _default_ack_error(data)

    @model_validator(mode="after")
    def _check(self) -> "PerpsPostOrderAck":
        if self.status == "ok" and self.order_id is None:
            msg = "expected Perps post order acknowledgement order id"
            raise ValueError(msg)
        return self


class _CancelTarget(BaseModel):
    @field_validator("order_id", mode="before")
    @classmethod
    def _id(cls, value: object) -> object:
        return None if value is None else parse_uint64(value)

    order_id: PerpsOrderId | None = Field(default=None, validation_alias="oid", strict=True, ge=0)
    client_order_id: str | None = Field(
        default=None, validation_alias="coid", pattern=r"^[0-9a-f]{32}$"
    )


class PerpsCancelOrderSuccess(_CancelTarget):
    """A successfully cancelled Perps order."""

    status: Literal["ok"]


class PerpsCancelOrderUnknown(_CancelTarget):
    """Reconcile this order before attempting another cancellation."""

    status: Literal["unknown"]


class PerpsCancelOrderRejection(_CancelTarget):
    """A rejected Perps order cancellation."""

    status: Literal["err"]
    error: PerpsCancelOrderErrorCode | str

    @field_validator("error", mode="before")
    @classmethod
    def _parse_error(cls, value: object) -> PerpsCancelOrderErrorCode | str:
        if not isinstance(value, str) or not value:
            raise ValueError("expected a non-empty cancellation rejection code")
        try:
            return PerpsCancelOrderErrorCode(value)
        except ValueError:
            return value


PerpsCancelOrderResult: TypeAlias = Annotated[
    PerpsCancelOrderSuccess | PerpsCancelOrderRejection | PerpsCancelOrderUnknown,
    Field(discriminator="status"),
]
"""Result of one Perps order cancellation."""


class PerpsCancelAllOrdersResponse(BaseModel):
    """Accepted response for a Perps cancel-all request."""

    status: Literal["ok"]


class PerpsAutoCancelResponse(BaseModel):
    """Accepted response for a Perps auto-cancel update.

    ``deadline`` echoes the armed cancellation time, or ``None`` when the
    schedule was disarmed.
    """

    status: Literal["ok"]
    deadline: datetime | None

    @field_validator("deadline", mode="before")
    @classmethod
    def _parse_deadline(cls, value: object) -> object:
        return _parse_auto_cancel_deadline(value)


class PerpsUpdateLeverageResult(BaseModel):
    """Result of a Perps leverage update."""

    status: Literal["ok"]
    instrument_id: PerpsInstrumentId
    leverage: int
    cross_margin: bool = Field(validation_alias="cross")


class PerpsLeverageUpdateRejection(BaseModel):
    """Per-instrument rejection from a batch leverage update.

    An ``internal_error`` means whether the update was applied is unknown.
    """

    status: Literal["err"]
    instrument_id: PerpsInstrumentId
    error: str = Field(min_length=1)


class PerpsLeverageUpdateUnknown(BaseModel):
    """Reconcile the instrument before attempting another leverage update."""

    status: Literal["unknown"]
    instrument_id: PerpsInstrumentId


PerpsBatchLeverageResult: TypeAlias = (
    PerpsUpdateLeverageResult | PerpsLeverageUpdateRejection | PerpsLeverageUpdateUnknown
)


__all__ = [
    "PerpsAutoCancelResponse",
    "PerpsCancelAllOrdersResponse",
    "PerpsCancelOrderErrorCode",
    "PerpsCancelOrderRejection",
    "PerpsCancelOrderUnknown",
    "PerpsBatchLeverageResult",
    "PerpsCancelOrderResult",
    "PerpsCancelOrderSuccess",
    "PerpsFill",
    "PerpsLiquidationDetails",
    "PerpsLiquidationMethod",
    "PerpsOrder",
    "PerpsPostOrderAck",
    "PerpsLeverageUpdateRejection",
    "PerpsLeverageUpdateUnknown",
    "PerpsTpSlOrderFields",
    "PerpsUpdateLeverageResult",
]

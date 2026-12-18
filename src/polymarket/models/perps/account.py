"""Perps account models."""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, cast

from pydantic import AliasChoices, Field, field_validator, model_validator

from polymarket.models.base import BaseModel
from polymarket.models.perps._validators import (
    _coerce_decimalish,  # pyright: ignore[reportPrivateUsage]
    _parse_auto_cancel_deadline,  # pyright: ignore[reportPrivateUsage]
    _require_epoch_ms,  # pyright: ignore[reportPrivateUsage]
    parse_uint64,
)
from polymarket.models.perps.types import (
    PerpsEntityId,
    PerpsFundingPaymentId,
    PerpsInstrumentId,
)


class PerpsBalance(BaseModel):
    """One asset balance in the Perps account."""

    asset: str
    balance: Decimal
    value: Decimal

    @field_validator("balance", "value", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)


class PerpsAutoCancelStatus(BaseModel):
    """Current auto-cancel state for the account.

    ``deadline`` is the armed cancellation time, or ``None`` when no schedule
    is armed. ``triggered`` counts today's fires, ``daily_limit`` is the
    maximum triggers allowed per UTC day, and ``next_reset`` is when the
    daily counter resets.
    """

    deadline: datetime | None
    triggered: int
    daily_limit: int
    next_reset: datetime

    @field_validator("deadline", mode="before")
    @classmethod
    def _parse_deadline(cls, value: object) -> object:
        return _parse_auto_cancel_deadline(value)

    @field_validator("next_reset", mode="before")
    @classmethod
    def _parse_timestamp(cls, value: object) -> object:
        return _require_epoch_ms(value)


class PerpsAccountStats(BaseModel):
    """Rolling 7-day trading statistics for the Perps account."""

    volume_7d: Decimal
    taker_volume_7d: Decimal
    maker_volume_7d: Decimal
    account_maker_share_7d: Decimal
    entity_maker_share_7d: Decimal | None = None
    entity_id: PerpsEntityId | None = None
    entity_name: str | None = None

    @field_validator(
        "volume_7d",
        "taker_volume_7d",
        "maker_volume_7d",
        "account_maker_share_7d",
        "entity_maker_share_7d",
        mode="before",
    )
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)


class PerpsPosition(BaseModel):
    """One open Perps position."""

    instrument_id: PerpsInstrumentId
    symbol: str
    size: Decimal
    entry_price: Decimal
    leverage: int
    cross: bool
    initial_margin: Decimal
    maintenance_margin: Decimal
    position_value: Decimal
    liquidation_price: Decimal | None
    unrealized_pnl: Decimal
    return_on_equity: Decimal
    cumulative_funding: Decimal
    adl_index: Literal[0, 1, 2, 3] | None
    """Auto-deleveraging risk tier; higher values indicate higher risk."""

    @field_validator("adl_index", mode="before")
    @classmethod
    def _parse_adl_index(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("ADL index must be an integer tier")
        return value

    @field_validator(
        "size",
        "entry_price",
        "initial_margin",
        "maintenance_margin",
        "position_value",
        "liquidation_price",
        "unrealized_pnl",
        "return_on_equity",
        "cumulative_funding",
        mode="before",
    )
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return None if value is None else _coerce_decimalish(value)


class PerpsMarginSummary(BaseModel):
    """Account-wide margin totals."""

    total_account_value: Decimal
    available_order_margin: Decimal
    """Collateral available for additional order initial margin, in USD."""
    total_initial_margin: Decimal
    total_maintenance_margin: Decimal
    total_position_value: Decimal

    @field_validator(
        "total_account_value",
        "available_order_margin",
        "total_initial_margin",
        "total_maintenance_margin",
        "total_position_value",
        mode="before",
    )
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)


class PerpsPortfolio(BaseModel):
    """Portfolio snapshot for the Perps account."""

    positions: tuple[PerpsPosition, ...]
    margin: PerpsMarginSummary
    withdrawable: Decimal
    in_liquidation: bool
    fee_tier: int = Field(strict=True)
    """Zero-based index into the perpetual fee schedule's tiers."""
    timestamp: datetime

    @field_validator("withdrawable", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)

    @field_validator("timestamp", mode="before")
    @classmethod
    def _parse_timestamp(cls, value: object) -> object:
        return _require_epoch_ms(value)


class PerpsFundingPayment(BaseModel):
    """One funding payment applied to a position."""

    id: PerpsFundingPaymentId
    instrument_id: PerpsInstrumentId = Field(validation_alias=AliasChoices("instrument_id", "iid"))
    size: Decimal = Field(validation_alias=AliasChoices("size", "sz"))
    funding_rate: Decimal = Field(validation_alias=AliasChoices("funding_rate", "fr"))
    funding_asset: str = Field(validation_alias=AliasChoices("funding_asset", "fua"))
    funding: Decimal = Field(validation_alias=AliasChoices("funding", "fund"))
    timestamp: datetime = Field(validation_alias=AliasChoices("timestamp", "ts"))

    @field_validator("size", "funding_rate", "funding", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)

    @field_validator("timestamp", mode="before")
    @classmethod
    def _parse_timestamp(cls, value: object) -> object:
        return _require_epoch_ms(value)


class PerpsFundingPeriodPayment(BaseModel):
    """Payment for one inclusive funding period."""

    id: PerpsFundingPaymentId
    period_id: int
    instrument_id: PerpsInstrumentId
    size: Decimal
    funding_asset: str
    funding: Decimal
    period_rate: Decimal
    timestamp: datetime

    @model_validator(mode="before")
    @classmethod
    def _from_payment(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        raw = cast(dict[str, Any], data)
        if "kind" not in raw:
            return raw
        if raw["kind"] != "payment":
            raise ValueError("expected a funding payment")
        return {
            **raw,
            "period_id": parse_uint64(raw["period_id"]),
            "funding_asset": raw["asset"],
            "timestamp": _require_epoch_ms(parse_uint64(raw["timestamp_ns"]) // 1_000_000),
            "funding": Decimal(f"{int(raw['payment_atoms'])}e-6"),
            "period_rate": Decimal(f"{int(raw['rate_nano'])}e-9"),
        }


class PerpsAccountConfig(BaseModel):
    """Leverage configuration for one instrument."""

    instrument_id: PerpsInstrumentId
    leverage: int
    cross: bool


class PerpsEquityPoint(BaseModel):
    """One account equity observation."""

    timestamp: datetime
    equity: Decimal

    @model_validator(mode="before")
    @classmethod
    def _from_tuple(cls, data: object) -> object:
        if isinstance(data, dict):
            data = cast(dict[str, Any], data)
            if "timestamp_ns" not in data:
                return data
            return {
                "timestamp": parse_uint64(data["timestamp_ns"]) // 1000000,
                "equity": data["equity"],
            }
        if not isinstance(data, (list, tuple)):
            return data
        entries = cast("Sequence[object]", data)
        if len(entries) != 2:
            return list(entries)
        return {"timestamp": entries[0], "equity": entries[1]}

    @field_validator("timestamp", mode="before")
    @classmethod
    def _parse_timestamp(cls, value: object) -> object:
        return _require_epoch_ms(value)

    @field_validator("equity", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)


class PerpsPnlPoint(BaseModel):
    """One account profit-and-loss observation."""

    timestamp: datetime
    pnl: Decimal

    @model_validator(mode="before")
    @classmethod
    def _from_tuple(cls, data: object) -> object:
        if isinstance(data, dict):
            data = cast(dict[str, Any], data)
            if "timestamp_ns" not in data:
                return data
            return {"timestamp": parse_uint64(data["timestamp_ns"]) // 1000000, "pnl": data["net"]}
        if not isinstance(data, (list, tuple)):
            return data
        entries = cast("Sequence[object]", data)
        if len(entries) != 2:
            return list(entries)
        return {"timestamp": entries[0], "pnl": entries[1]}

    @field_validator("timestamp", mode="before")
    @classmethod
    def _parse_timestamp(cls, value: object) -> object:
        return _require_epoch_ms(value)

    @field_validator("pnl", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)


__all__ = [
    "PerpsAccountConfig",
    "PerpsAccountStats",
    "PerpsAutoCancelStatus",
    "PerpsBalance",
    "PerpsEquityPoint",
    "PerpsFundingPayment",
    "PerpsFundingPeriodPayment",
    "PerpsMarginSummary",
    "PerpsPnlPoint",
    "PerpsPortfolio",
    "PerpsPosition",
]

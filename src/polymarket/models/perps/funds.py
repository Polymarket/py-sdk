"""Perps deposit and withdrawal models."""

from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from pydantic import Field, field_validator, model_validator

from polymarket.models.base import BaseModel
from polymarket.models.perps._validators import (
    _coerce_decimalish,  # pyright: ignore[reportPrivateUsage]
    _parse_epoch_ms,  # pyright: ignore[reportPrivateUsage]
    _parse_tx_hash,  # pyright: ignore[reportPrivateUsage]
    _require_epoch_ms,  # pyright: ignore[reportPrivateUsage]
    parse_uint64,
)
from polymarket.models.perps.types import (
    PerpsDepositStatus,
    PerpsInternalTransferDirection,
    PerpsInternalTransferId,
    PerpsInternalTransferType,
    PerpsKnownInternalTransferType,
    PerpsWithdrawalId,
    PerpsWithdrawalStatus,
)


class PerpsInternalTransfer(BaseModel):
    """One settled collateral transfer, with an exact amount in token units."""

    transfer_id: PerpsInternalTransferId = Field(strict=True, ge=0)
    type: PerpsInternalTransferType | None
    asset_id: int
    amount_atoms: int = Field(strict=True, ge=0, lt=2**256)
    amount: Decimal | None
    direction: PerpsInternalTransferDirection
    counterparty: str | None
    label: str | None = None
    created_at: datetime = Field(validation_alias="created_timestamp")

    @model_validator(mode="before")
    @classmethod
    def _from_activity(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        raw = cast(dict[str, Any], data)
        if "kind" not in raw:
            return raw
        if raw["kind"] != "transfers" or raw["direction"] not in ("incoming", "outgoing"):
            raise ValueError("expected an internal transfer")
        atoms = raw["amount_atoms"]
        if (
            not isinstance(atoms, str)
            or not atoms.isascii()
            or not atoms.isdecimal()
            or len(atoms) > 78
        ):
            raise ValueError("invalid transfer amount in atoms")
        return {
            **raw,
            "transfer_id": parse_uint64(raw["event_id"]),
            "amount_atoms": int(atoms),
            "created_timestamp": parse_uint64(raw["timestamp_ns"]) // 1000000,
            "type": raw.get("type"),
            "amount": raw.get("amount"),
            "counterparty": raw.get("counterparty"),
            "direction": "in" if raw["direction"] == "incoming" else "out",
        }

    @field_validator("type", mode="before")
    @classmethod
    def _parse_type(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError("expected a nonempty transfer classification")
        try:
            return PerpsKnownInternalTransferType(value)
        except ValueError:
            return value

    @field_validator("amount", mode="before")
    @classmethod
    def _parse_amount(cls, value: object) -> object:
        return _coerce_decimalish(value)

    @field_validator("created_at", mode="before")
    @classmethod
    def _parse_created_at(cls, value: object) -> object:
        return _require_epoch_ms(value)


class PerpsDeposit(BaseModel):
    """One deposit into the Perps account."""

    hash: str
    asset: str
    amount: Decimal
    status: PerpsDepositStatus
    from_address: str = Field(validation_alias="from")
    to: str
    confirmations: int
    required_confirmations: int
    created_at: datetime = Field(validation_alias="created_timestamp")
    confirmed_at: datetime | None = Field(default=None, validation_alias="confirmed_timestamp")

    @field_validator("amount", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)

    @field_validator("created_at", mode="before")
    @classmethod
    def _parse_created_at(cls, value: object) -> object:
        return _require_epoch_ms(value)

    @field_validator("confirmed_at", mode="before")
    @classmethod
    def _parse_confirmed_at(cls, value: object) -> object:
        return _parse_epoch_ms(value)


class PerpsDepositUpdate(BaseModel):
    """Streaming status update for one Perps deposit."""

    hash: str | None = None
    asset: str
    amount: Decimal
    status: PerpsDepositStatus

    @field_validator("hash", mode="before")
    @classmethod
    def _parse_hash(cls, value: object) -> object:
        return _parse_tx_hash(value)

    @field_validator("amount", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)


class PerpsWithdrawal(BaseModel):
    """One withdrawal from the Perps account."""

    withdrawal_id: PerpsWithdrawalId = Field(validation_alias="withdraw_id")
    asset: str
    amount: Decimal
    fee: Decimal
    status: PerpsWithdrawalStatus
    to: str
    hash: str | None = None
    confirmations: int
    required_confirmations: int
    created_at: datetime = Field(validation_alias="created_timestamp")
    confirmed_at: datetime | None = Field(default=None, validation_alias="confirmed_timestamp")

    @field_validator("amount", "fee", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)

    @field_validator("hash", mode="before")
    @classmethod
    def _parse_hash(cls, value: object) -> object:
        return _parse_tx_hash(value)

    @field_validator("created_at", mode="before")
    @classmethod
    def _parse_created_at(cls, value: object) -> object:
        return _require_epoch_ms(value)

    @field_validator("confirmed_at", mode="before")
    @classmethod
    def _parse_confirmed_at(cls, value: object) -> object:
        return _parse_epoch_ms(value)


class PerpsWithdrawalUpdate(BaseModel):
    """Streaming status update for one Perps withdrawal."""

    withdrawal_id: PerpsWithdrawalId = Field(validation_alias="withdraw_id")
    asset: str
    amount: Decimal
    fee: Decimal
    status: PerpsWithdrawalStatus
    to: str
    hash: str | None = None

    @field_validator("amount", "fee", mode="before")
    @classmethod
    def _parse_decimal(cls, value: object) -> object:
        return _coerce_decimalish(value)

    @field_validator("hash", mode="before")
    @classmethod
    def _parse_hash(cls, value: object) -> object:
        return _parse_tx_hash(value)


__all__ = [
    "PerpsInternalTransfer",
    "PerpsDeposit",
    "PerpsDepositUpdate",
    "PerpsWithdrawal",
    "PerpsWithdrawalUpdate",
]

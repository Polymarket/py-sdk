from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal, TypeAlias, cast

from pydantic import AliasChoices, Field, computed_field, field_validator, model_validator

from polymarket.models._validators import parse_decimal_string
from polymarket.models.base import BaseModel
from polymarket.models.clob._validators import (
    _parse_expiration_timestamp,  # pyright: ignore[reportPrivateUsage]
    _prefer_match_time_micro,  # pyright: ignore[reportPrivateUsage]
    _require_epoch_or_iso_timestamp,  # pyright: ignore[reportPrivateUsage]
)
from polymarket.models.types import ClobAssetId, ConditionId, OrderSide
from polymarket.types import EvmAddress

AssetType: TypeAlias = Literal["COLLATERAL", "CONDITIONAL", "CONDITIONAL-V2"]

TradeStatus: TypeAlias = Literal[
    "MATCHED",
    "MATCHED_NOT_BROADCASTED",
    "MINED",
    "CONFIRMED",
    "RETRYING",
    "FAILED",
]
"""Lifecycle status of a trade, from creation through on-chain settlement.

``CONFIRMED`` and ``FAILED`` are the terminal states.
``MATCHED_NOT_BROADCASTED`` currently appears only on trades read via
account trade listings, not on user stream trade events.
"""


def _normalize_trade_status(value: object) -> object:
    # Trade statuses arrive in two wire forms: REST endpoints serialize the
    # raw prefixed constants ("TRADE_STATUS_CONFIRMED") while stream events
    # use plain values ("CONFIRMED"). Normalize both to the plain form.
    if isinstance(value, str) and value.startswith("TRADE_STATUS_"):
        return value[len("TRADE_STATUS_") :]
    return value


def _empty_string_to_none(value: object) -> object:
    return None if value == "" else value


class OpenOrder(BaseModel):
    """Open order owned by an account."""

    id: str
    market: ConditionId = Field(
        description="Deprecated: use condition_id. Retained for backward compatibility."
    )
    condition_id: ConditionId = Field(
        validation_alias="market",
        description="Condition ID for the market associated with this order.",
    )
    asset_id: ClobAssetId = Field(validation_alias=AliasChoices("asset_id", "token_id"))
    owner: str
    maker_address: str = Field(validation_alias="maker_address")
    side: OrderSide
    price: Decimal
    original_size: Decimal = Field(validation_alias="original_size")
    size_matched: Decimal = Field(validation_alias="size_matched")
    outcome: str
    order_type: str = Field(validation_alias="order_type")
    status: str
    associate_trades: tuple[str, ...] = Field(
        default=(),
        validation_alias="associate_trades",
        description=(
            "Deprecated: use size_matched or account trade records to track fills. "
            "May be empty when omitted by the API."
        ),
    )
    created_at: datetime = Field(validation_alias="created_at")
    expires_at: datetime | None = Field(default=None, validation_alias="expiration")

    @computed_field
    @property
    def token_id(self) -> ClobAssetId:
        """Deprecated alias for :attr:`asset_id`."""

        return self.asset_id

    _validate_decimals = field_validator("price", "original_size", "size_matched", mode="before")(
        parse_decimal_string
    )
    _validate_created_at = field_validator("created_at", mode="before")(
        _require_epoch_or_iso_timestamp
    )
    _validate_expires_at = field_validator("expires_at", mode="before")(_parse_expiration_timestamp)

    def _repr_html_(self) -> str:
        from polymarket._jupyter import card, safe_html_repr, truncate_mid

        @safe_html_repr
        def render(self: OpenOrder) -> str:
            title = f"OpenOrder  ·  {self.side}  ·  {self.status}"
            rows: list[tuple[str, str]] = [
                ("id", truncate_mid(self.id)),
                ("price", str(self.price)),
                ("size", str(self.original_size)),
                ("matched", str(self.size_matched)),
                ("market", truncate_mid(self.market)),
            ]
            return card(title, rows=rows)

        return render(self)


class WalletOpenOrder(BaseModel):
    """Live order on a Deposit Wallet, with the signer that placed it."""

    id: str
    condition_id: ConditionId = Field(validation_alias="market")
    asset_id: ClobAssetId
    maker_address: EvmAddress
    signer_address: EvmAddress
    owner: str | None = Field(
        default=None,
        description="API key identifier when disclosed, or None when withheld.",
    )
    side: OrderSide
    price: Decimal
    original_size: Decimal
    size_matched: Decimal
    outcome: str
    order_type: str
    status: str
    created_at: datetime
    expires_at: datetime | None = Field(default=None, validation_alias="expiration")

    _validate_owner = field_validator("owner", mode="before")(_empty_string_to_none)
    _validate_decimals = field_validator("price", "original_size", "size_matched", mode="before")(
        parse_decimal_string
    )
    _validate_created_at = field_validator("created_at", mode="before")(
        _require_epoch_or_iso_timestamp
    )
    _validate_expires_at = field_validator("expires_at", mode="before")(_parse_expiration_timestamp)


class MakerOrder(BaseModel):
    """Maker-side fill information attached to a trade."""

    order_id: str = Field(validation_alias="order_id")
    asset_id: ClobAssetId = Field(validation_alias=AliasChoices("asset_id", "token_id"))
    maker_address: str = Field(validation_alias="maker_address")
    owner: str
    side: OrderSide
    price: Decimal
    matched_amount: Decimal = Field(validation_alias="matched_amount")
    outcome: str
    fee_rate_bps: Decimal | None = Field(default=None, validation_alias="fee_rate_bps")

    @computed_field
    @property
    def token_id(self) -> ClobAssetId:
        """Deprecated alias for :attr:`asset_id`."""

        return self.asset_id

    _validate_decimals = field_validator("price", "matched_amount", "fee_rate_bps", mode="before")(
        parse_decimal_string
    )

    _empty_fee_rate_to_none = field_validator("fee_rate_bps", mode="before")(_empty_string_to_none)


class ClobTrade(BaseModel):
    """Executed trade for an account or market."""

    id: str
    market: ConditionId = Field(
        description="Deprecated: use condition_id. Retained for backward compatibility."
    )
    condition_id: ConditionId = Field(
        validation_alias="market",
        description="Condition ID for the market associated with this trade.",
    )
    asset_id: ClobAssetId = Field(validation_alias=AliasChoices("asset_id", "token_id"))
    owner: str
    maker_address: str = Field(validation_alias="maker_address")
    taker_order_id: str = Field(validation_alias="taker_order_id")
    side: OrderSide
    trader_side: Literal["TAKER", "MAKER"] = Field(validation_alias="trader_side")
    price: Decimal
    size: Decimal
    outcome: str
    status: TradeStatus
    fee_rate_bps: Decimal = Field(validation_alias="fee_rate_bps")
    bucket_index: int = Field(validation_alias="bucket_index")
    transaction_hash: str | None = Field(
        default=None,
        validation_alias="transaction_hash",
        description="Transaction hash, or None when unavailable.",
    )
    maker_orders: tuple[MakerOrder, ...] = Field(validation_alias="maker_orders")
    matched_at: datetime = Field(
        validation_alias="match_time",
        description="Match time, with microsecond precision when available.",
    )
    updated_at: datetime = Field(validation_alias="last_update")

    @model_validator(mode="before")
    @classmethod
    def _use_match_time_micro(cls, data: object) -> object:
        return _prefer_match_time_micro(data)

    @computed_field
    @property
    def token_id(self) -> ClobAssetId:
        """Deprecated alias for :attr:`asset_id`."""

        return self.asset_id

    _validate_decimals = field_validator("price", "size", "fee_rate_bps", mode="before")(
        parse_decimal_string
    )
    _validate_status = field_validator("status", mode="before")(_normalize_trade_status)
    _validate_timestamps = field_validator("matched_at", "updated_at", mode="before")(
        _require_epoch_or_iso_timestamp
    )

    _empty_transaction_hash_to_none = field_validator("transaction_hash", mode="before")(
        _empty_string_to_none
    )

    def _repr_html_(self) -> str:
        from polymarket._jupyter import card, safe_html_repr, truncate_mid

        @safe_html_repr
        def render(self: ClobTrade) -> str:
            title = f"Trade  ·  {self.side}  ·  {self.matched_at.isoformat()}"
            rows: list[tuple[str, str]] = [
                ("price", str(self.price)),
                ("size", str(self.size)),
                ("market", truncate_mid(self.market)),
                ("id", truncate_mid(self.id)),
            ]
            return card(title, rows=rows)

        return render(self)


class BalanceAllowance(BaseModel):
    """Balance and allowance values for an asset in base units."""

    balance: int
    allowances: dict[str, int]

    @field_validator("balance", mode="before")
    @classmethod
    def _parse_balance(cls, value: object) -> int:
        return _parse_base_units(value, "balance")

    @field_validator("allowances", mode="before")
    @classmethod
    def _parse_allowances(cls, value: object) -> object:
        if not isinstance(value, dict):
            msg = f"allowances must be a mapping, got {type(value).__name__}"
            raise ValueError(msg)
        items = cast(dict[object, object], value).items()
        result: dict[str, int] = {}
        for key, raw in items:
            if not isinstance(key, str):
                msg = f"allowances key must be a string, got {type(key).__name__}"
                raise ValueError(msg)
            result[key] = _parse_base_units(raw, f"allowances[{key}]")
        return result


def _parse_base_units(value: object, name: str) -> int:
    if isinstance(value, bool):
        msg = f"{name} must be an integer, got bool"
        raise ValueError(msg)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError as error:
            msg = f"{name} must be a base-units integer, got {value!r}"
            raise ValueError(msg) from error
    msg = f"{name} must be an integer or numeric string, got {type(value).__name__}"
    raise ValueError(msg)


__all__ = [
    "AssetType",
    "BalanceAllowance",
    "ClobTrade",
    "MakerOrder",
    "OpenOrder",
    "WalletOpenOrder",
]

"""Persistable delegated Perps session credentials."""

from datetime import UTC, datetime

from pydantic import ConfigDict, Field, field_serializer, field_validator

from polymarket.models.base import BaseModel


class PerpsCredentials(BaseModel):
    """Delegation for a retail trading session. Store the JSON dump privately."""

    model_config = ConfigDict(hide_input_in_errors=True, revalidate_instances='always')

    account_id: int = Field(strict=True, gt=0, lt=2**32)
    private_key: str = Field(pattern=r"^0x[0-9a-fA-F]{64}$", repr=False)
    expires_at: datetime
    nonce: int = Field(strict=True, ge=0, lt=2**64)
    scope: int = Field(strict=True, gt=0, lt=2**32)
    wallet_signature: str = Field(pattern=r"^0x[0-9a-fA-F]{130}$", repr=False)

    @field_validator("nonce", mode="before")
    @classmethod
    def _parse_nonce(cls, value: object) -> object:
        if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
            if value == "0" or not value.startswith("0"):
                return int(value)
        return value

    @field_serializer("nonce", when_used="json")
    def _dump_nonce(self, value: int) -> str:
        return str(value)

    @field_validator("expires_at", mode="before")
    @classmethod
    def _parse_expiry(cls, value: object) -> object:
        if isinstance(value, str):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime):
            raise ValueError("expected a timezone-aware ISO timestamp")
        return value

    @field_validator("expires_at")
    @classmethod
    def _utc_expiry(cls, value: datetime) -> datetime:
        if value.utcoffset() is None or value.microsecond % 1000:
            raise ValueError("expected a timezone-aware expiry with millisecond precision")
        return value.astimezone(UTC)

    def _repr_html_(self) -> str:
        from polymarket._jupyter import card

        return card(
            "PerpsCredentials",
            rows=[
                ("account_id", str(self.account_id)),
                ("expires_at", self.expires_at.isoformat()),
            ],
        )


__all__ = ["PerpsCredentials"]

"""Certified account histories and their query-bound continuation cursors."""

from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from polymarket._internal.actions.perps.paging import (
    as_json_dict,
    decode_perps_cursor,
    encode_perps_cursor,
)
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import UnexpectedResponseError, UserInputError
from polymarket.models.base import BaseModel as SdkModel
from polymarket.models.perps.types import (
    PerpsDepositStatus,
    PerpsPnlInterval,
)
from polymarket.pagination import AsyncPaginator, Page

_T = TypeVar("_T", bound=SdkModel)


class TimeRange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start_timestamp: int = Field(ge=0)
    end_timestamp: int = Field(ge=0)

    @model_validator(mode="after")
    def check_bounds(self) -> "TimeRange":
        if self.start_timestamp > self.end_timestamp:
            raise ValueError("start must be at or before end")
        return self


class MoneyRange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start_timestamp: int | None = Field(default=None, ge=0)
    end_timestamp: int | None = Field(default=None, ge=0)
    hash: str | None = None


class DepositRange(MoneyRange):
    deposit_status: PerpsDepositStatus | None = None


class WithdrawalRange(MoneyRange):
    withdrawal_status: Literal["pending", "confirmed", "removed", "failed"] | None = None


class PortfolioRange(TimeRange):
    interval: PerpsPnlInterval


class FundingRange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start_period: int = Field(default=0, ge=0, lt=2**64)
    end_period: int = Field(default=2**64 - 1, ge=0, lt=2**64)
    instrument_id: int | None = Field(default=None, ge=0, lt=2**32)
    page_size: int = Field(default=100, gt=0)

    @model_validator(mode="after")
    def check_bounds(self) -> "FundingRange":
        if self.start_period > self.end_period:
            raise ValueError("start_period must be at or before end_period")
        return self


def history(
    api: AsyncTransport,
    path: str,
    model: type[_T],
    bounds: type[BaseModel],
    query: dict[str, Any],
    *,
    cursor: str | None,
    selector: dict[str, str],
) -> AsyncPaginator[_T]:
    kind = "perpsV2:" + path + ":" + ",".join(selector.values())

    def validate(raw: object) -> dict[str, Any]:
        try:
            return bounds.model_validate(raw).model_dump(exclude_none=True)
        except ValidationError as error:
            raise UserInputError("Invalid Perps history range") from error

    initial = validate(query) if cursor is None else None

    async def fetch(page_cursor: str | None) -> Page[_T]:
        upstream = None
        if page_cursor is not None:
            state = decode_perps_cursor(page_cursor, kind=kind)
            upstream = state.get("cursor")
            if not isinstance(upstream, str) or not upstream:
                raise UserInputError("Invalid Perps history cursor")
            filters = validate(state.get("query"))
        else:
            assert initial is not None
            filters = initial
        reply = as_json_dict(
            await api.get_json(path, params={**filters, **selector, "cursor": upstream})
        )
        if (
            reply is None
            or type(reply.get("more")) is not bool
            or ("metric" in selector and selector["metric"] != reply.get("metric"))
        ):
            raise UnexpectedResponseError("Invalid Perps history page")
        items = model.parse_response_list(reply.get("data"))
        if not reply["more"]:
            return Page(items=items, has_more=False)
        token = reply.get("next_cursor" if "metric" in selector else "cursor")
        if not isinstance(token, str) or not token or token == upstream:
            raise UnexpectedResponseError("Invalid Perps history continuation")
        return Page(
            items=items,
            has_more=True,
            next_cursor=encode_perps_cursor({"kind": kind, "cursor": token, "query": filters}),
        )

    return AsyncPaginator(fetch=fetch, initial_cursor=cursor)

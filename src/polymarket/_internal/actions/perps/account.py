"""Perps authenticated account reads."""

import base64
import json
import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any, TypeVar

from pydantic import Field

from polymarket._internal.actions.perps.paging import (
    NINETY_DAYS_MS,
    as_json_dict,
    decode_perps_notifications_cursor,
    encode_perps_cursor,
    parse_data_envelope,
    to_epoch_ms,
)
from polymarket._internal.actions.perps.retail_history import (
    DepositRange,
    FundingRange,
    PortfolioRange,
    TimeRange,
    WithdrawalRange,
    history,
)
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import RequestRejectedError, UnexpectedResponseError, UserInputError
from polymarket.models.base import BaseModel
from polymarket.models.perps.account import (
    PerpsAccountConfig,
    PerpsAccountStats,
    PerpsAutoCancelStatus,
    PerpsBalance,
    PerpsEquityPoint,
    PerpsFundingPeriodPayment,
    PerpsPnlPoint,
    PerpsPortfolio,
)
from polymarket.models.perps.funds import PerpsDeposit, PerpsInternalTransfer, PerpsWithdrawal
from polymarket.models.perps.notifications import (
    PerpsNotificationEntry,
    PerpsNotificationsPage,
    PerpsNotificationsPaginator,
)
from polymarket.models.perps.orders import PerpsFill, PerpsOrder
from polymarket.models.perps.requests import validate_client_order_id
from polymarket.models.perps.types import (
    PerpsDepositStatus,
    PerpsPnlInterval,
    PerpsSortDirection,
    PerpsWithdrawalStatus,
)
from polymarket.pagination import AsyncPaginator, Page

_M = TypeVar("_M", bound=BaseModel)

_PNL_INTERVALS = ("1h", "4h", "1d", "1w")
_FUND_STATUSES = ("pending", "confirmed", "removed")
_SORT_DIRECTIONS = ("desc", "asc")
_WITHDRAWAL_STATUSES = ("pending", "confirmed", "removed", "failed")


async def fetch_balances(api: AsyncTransport) -> tuple[PerpsBalance, ...]:
    return PerpsBalance.parse_response_list(await api.get_json("/v1/account/balances"))


async def fetch_portfolio(api: AsyncTransport) -> PerpsPortfolio:
    return PerpsPortfolio.parse_response(await api.get_json("/v1/account/portfolio"))


async def fetch_stats(api: AsyncTransport) -> PerpsAccountStats:
    return PerpsAccountStats.parse_response(await api.get_json("/v1/account/stats"))


async def fetch_auto_cancel_status(api: AsyncTransport) -> PerpsAutoCancelStatus:
    return PerpsAutoCancelStatus.parse_response(await api.get_json("/v2/account/lease"))


async def fetch_account_config(
    api: AsyncTransport, *, instrument_id: int | None = None
) -> tuple[PerpsAccountConfig, ...]:
    return PerpsAccountConfig.parse_response_list(
        await api.get_json("/v1/account/config", params={"instrument_id": instrument_id})
    )


async def fetch_open_orders(
    api: AsyncTransport, *, instrument_id: int | None = None
) -> tuple[PerpsOrder, ...]:
    return PerpsOrder.parse_response_list(
        await api.get_json("/v1/account/open-orders", params={"instrument_id": instrument_id})
    )


async def fetch_orders(
    api: AsyncTransport,
    *,
    order_id: int | None = None,
    client_order_id: str | None = None,
    instrument_id: int | None = None,
    start: datetime | int | None = None,
    end: datetime | int | None = None,
) -> tuple[PerpsOrder, ...]:
    if client_order_id is not None:
        validate_client_order_id(client_order_id)
    return PerpsOrder.parse_response_list(
        await api.get_json(
            "/v1/account/orders",
            params={
                "order_id": order_id,
                "client_order_id": client_order_id,
                "instrument_id": instrument_id,
                "start_timestamp": to_epoch_ms("start", start),
                "end_timestamp": to_epoch_ms("end", end),
            },
        )
    )


def list_fills(
    api: AsyncTransport,
    *,
    instrument_id: int | None = None,
    start: datetime | int | None = None,
    end: datetime | int | None = None,
    sort: PerpsSortDirection | None = None,
    cursor: str | None = None,
) -> AsyncPaginator[PerpsFill]:
    if instrument_id is not None and (
        type(instrument_id) is not int or not 0 <= instrument_id <= 4_294_967_295
    ):
        raise UserInputError("instrument_id must be an unsigned 32-bit integer")
    if sort is not None and sort not in _SORT_DIRECTIONS:
        raise UserInputError(f"sort must be one of {list(_SORT_DIRECTIONS)}, got {sort!r}")
    start_ms = to_epoch_ms("start", start)
    end_ms = to_epoch_ms("end", end)

    async def fetch(page_cursor: str | None) -> Page[PerpsFill]:
        reply = as_json_dict(
            await api.get_json(
                "/v1/account/fills",
                params={
                    "instrument_id": instrument_id,
                    "start_timestamp": start_ms,
                    "end_timestamp": end_ms,
                    "sort": sort,
                    "cursor": page_cursor,
                },
            )
        )
        data, more = parse_data_envelope(reply)
        items = PerpsFill.parse_response_list(data)
        if not more:
            return Page(items=items, has_more=False)
        token = reply.get("cursor") if reply else None
        if not isinstance(token, str) or not token or token == page_cursor:
            raise UnexpectedResponseError("Invalid Perps fill cursor")
        return Page(items=items, has_more=True, next_cursor=token)

    return AsyncPaginator(fetch=fetch, initial_cursor=cursor)


def list_funding_payments(
    api: AsyncTransport,
    *,
    start_period: int = 0,
    end_period: int = 2**64 - 1,
    instrument_id: int | None = None,
    page_size: int = 100,
    cursor: str | None = None,
) -> AsyncPaginator[PerpsFundingPeriodPayment]:
    return history(
        api,
        "/v1/account/funding-series",
        PerpsFundingPeriodPayment,
        FundingRange,
        {
            "start_period": start_period,
            "end_period": end_period,
            "page_size": page_size,
            "instrument_id": instrument_id,
        },
        cursor=cursor,
        selector={},
    )


def list_deposits(
    api: AsyncTransport,
    *,
    deposit_status: PerpsDepositStatus | None = None,
    hash: str | None = None,
    start: datetime | int | None = None,
    end: datetime | int | None = None,
    cursor: str | None = None,
) -> AsyncPaginator[PerpsDeposit]:
    if deposit_status is not None and deposit_status not in _FUND_STATUSES:
        raise UserInputError(
            f"deposit_status must be one of {list(_FUND_STATUSES)}, got {deposit_status!r}"
        )
    return history(
        api,
        "/v1/account/deposits",
        PerpsDeposit,
        DepositRange,
        {
            "start_timestamp": to_epoch_ms("start", start),
            "end_timestamp": to_epoch_ms("end", end),
            "deposit_status": deposit_status,
            "hash": hash,
        },
        cursor=cursor,
        selector={},
    )


def list_withdrawals(
    api: AsyncTransport,
    *,
    withdrawal_status: PerpsWithdrawalStatus | None = None,
    hash: str | None = None,
    start: datetime | int | None = None,
    end: datetime | int | None = None,
    cursor: str | None = None,
) -> AsyncPaginator[PerpsWithdrawal]:
    if withdrawal_status is not None and withdrawal_status not in _WITHDRAWAL_STATUSES:
        raise UserInputError(
            f"withdrawal_status must be one of {list(_WITHDRAWAL_STATUSES)},"
            f" got {withdrawal_status!r}"
        )
    return history(
        api,
        "/v1/account/withdrawals",
        PerpsWithdrawal,
        WithdrawalRange,
        {
            "start_timestamp": to_epoch_ms("start", start),
            "end_timestamp": to_epoch_ms("end", end),
            "withdrawal_status": withdrawal_status,
            "hash": hash,
        },
        cursor=cursor,
        selector={},
    )


def list_internal_transfers(
    api: AsyncTransport,
    *,
    start: datetime | int | None = None,
    end: datetime | int | None = None,
    cursor: str | None = None,
) -> AsyncPaginator[PerpsInternalTransfer]:
    end_ms = to_epoch_ms("end", end) if end is not None else int(time.time() * 1000)
    assert end_ms is not None
    start_ms = to_epoch_ms("start", start) if start is not None else max(0, end_ms - NINETY_DAYS_MS)
    return history(
        api,
        "/v1/account/activity",
        PerpsInternalTransfer,
        TimeRange,
        {"start_timestamp": start_ms, "end_timestamp": end_ms},
        cursor=cursor,
        selector={"kind": "transfers"},
    )


class _PerpsNotificationsResponse(BaseModel):
    items: tuple[PerpsNotificationEntry, ...]
    unread: int = Field(ge=0)
    durable_source_seq: int = Field(ge=0)
    has_more: bool
    next_cursor: str | None


def list_notifications(
    api: AsyncTransport,
    *,
    since_seq: int | None = None,
    limit: int | None = None,
) -> PerpsNotificationsPaginator:
    if since_seq is not None and since_seq < 0:
        raise UserInputError("since_seq must be a non-negative int")
    if limit is not None and limit <= 0:
        raise UserInputError("limit must be a positive int")

    async def fetch(cursor: str | None) -> PerpsNotificationsPage:
        if cursor is None:
            state: dict[str, Any] = {"since_seq": since_seq, "limit": limit}
        else:
            state = decode_perps_notifications_cursor(cursor)
        response = _PerpsNotificationsResponse.parse_response(
            await api.get_json(
                "/v1/account/notifications",
                params={
                    "cursor": state.get("cursor"),
                    "since_seq": state.get("since_seq"),
                    "limit": state.get("limit"),
                },
            )
        )
        has_more = response.has_more and response.next_cursor is not None
        next_cursor = None
        if has_more:
            next_state: dict[str, Any] = {
                "kind": "perpsNotifications",
                "cursor": response.next_cursor,
            }
            if state.get("since_seq") is not None:
                next_state["since_seq"] = state["since_seq"]
            if state.get("limit") is not None:
                next_state["limit"] = state["limit"]
            next_cursor = encode_perps_cursor(next_state)
        return PerpsNotificationsPage(
            items=response.items,
            has_more=has_more,
            next_cursor=next_cursor,
            unread=response.unread,
            durable_source_seq=response.durable_source_seq,
        )

    return PerpsNotificationsPaginator(fetch=fetch)


def _encode_notifications_read_cursor(entry: PerpsNotificationEntry) -> str:
    # The upstream read cursor is base64url-encoded JSON keyed as {ts, id}.
    payload = json.dumps(
        {"ts": round(entry.timestamp.timestamp() * 1000), "id": entry.notification.id},
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


async def mark_notifications_read(
    api: AsyncTransport,
    *,
    ids: Sequence[str] | None = None,
    up_to: PerpsNotificationEntry | None = None,
) -> None:
    if (ids is None) == (up_to is None):
        raise UserInputError("Provide exactly one of ids or up_to")
    if ids is not None:
        if isinstance(ids, str | bytes):
            raise UserInputError("ids must be a sequence of notification ids, not a single string.")
        id_list = list(ids)
        if not id_list or any(not item for item in id_list):
            raise UserInputError("ids must be a non-empty sequence of notification ids")
        body: dict[str, Any] = {"ids": id_list}
    else:
        assert up_to is not None
        body = {"before": _encode_notifications_read_cursor(up_to)}
    ack = as_json_dict(await api.post_json("/v1/account/notifications/read", json=body))
    status = None if ack is None else ack.get("status")
    if status not in ("ok", "err"):
        raise UnexpectedResponseError(
            "Perps notifications read response did not match expected shape"
        )
    if status == "err":
        error = ack.get("error") if ack is not None else None
        raise RequestRejectedError(
            error
            if isinstance(error, str) and error
            else "Perps notifications read request was rejected.",
            status=200,
        )


def list_equity_history(
    api: AsyncTransport,
    *,
    interval: PerpsPnlInterval | None = None,
    start: datetime | int | None = None,
    end: datetime | int | None = None,
    cursor: str | None = None,
) -> AsyncPaginator[PerpsEquityPoint]:
    return history(
        api,
        "/v1/account/portfolio-series",
        PerpsEquityPoint,
        PortfolioRange,
        {
            "interval": interval,
            "start_timestamp": to_epoch_ms("start", start),
            "end_timestamp": to_epoch_ms("end", end)
            if end is not None
            else int(time.time() * 1000),
        },
        cursor=cursor,
        selector={"metric": "equity"},
    )


def list_pnl_history(
    api: AsyncTransport,
    *,
    interval: PerpsPnlInterval | None = None,
    start: datetime | int | None = None,
    end: datetime | int | None = None,
    cursor: str | None = None,
) -> AsyncPaginator[PerpsPnlPoint]:
    return history(
        api,
        "/v1/account/portfolio-series",
        PerpsPnlPoint,
        PortfolioRange,
        {
            "interval": interval,
            "start_timestamp": to_epoch_ms("start", start),
            "end_timestamp": to_epoch_ms("end", end)
            if end is not None
            else int(time.time() * 1000),
        },
        cursor=cursor,
        selector={"metric": "realized_pnl"},
    )


__all__ = [
    "fetch_account_config",
    "fetch_auto_cancel_status",
    "fetch_balances",
    "fetch_open_orders",
    "fetch_orders",
    "fetch_portfolio",
    "fetch_stats",
    "list_deposits",
    "list_equity_history",
    "list_fills",
    "list_funding_payments",
    "list_internal_transfers",
    "list_notifications",
    "list_pnl_history",
    "list_withdrawals",
    "mark_notifications_read",
]

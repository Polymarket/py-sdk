"""Authenticated Perps trading session over WebSocket."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import TracebackType
from typing import Any, Literal, Self, cast, overload

from eth_account.signers.local import LocalAccount
from pydantic import TypeAdapter, ValidationError

from polymarket._internal.actions.perps import account as _account
from polymarket._internal.actions.perps import builders as _builders
from polymarket._internal.actions.perps import chases as _chases
from polymarket._internal.actions.perps import position_snapshots as _position_snapshots
from polymarket._internal.actions.perps import retail_strategies as retail
from polymarket._internal.actions.perps import twaps as _twaps
from polymarket._internal.actions.perps.credentials import RetailCredential
from polymarket._internal.actions.perps.paging import to_epoch_ms
from polymarket._internal.actions.perps.signing import (
    now_ms,
)
from polymarket._internal.actions.perps.trading import (
    RawPerpsOrder,
    cancel_all_orders_op,
    create_orders_op,
    to_command_body_op,
    update_leverage_op,
    update_leverages_op,
    update_margin_op,
)
from polymarket._internal.actions.perps.trading import (
    place_order as place_perps_order,
)
from polymarket._internal.actions.perps.trading import (
    place_position_tp_sl as place_perps_position_tp_sl,
)
from polymarket._internal.actions.perps.trading import (
    post_orders as post_perps_orders,
)
from polymarket._internal.streams.perps.account_events import account_events
from polymarket._internal.streams.perps.connection import PerpsOrderEntry
from polymarket._internal.streams.perps.market_maker import MarketMakerOrderEntry
from polymarket._internal.streams.perps.retail import RetailAccountFeed, RetailOrderEntry
from polymarket._internal.ws.backoff import jittered_backoff
from polymarket.clients._transport import AsyncTransport, TransportOptions
from polymarket.errors import (
    AutoCancelDailyLimitError,
    PerpsCancelRetryError,
    RequestRejectedError,
    TransportError,
    UnexpectedResponseError,
    UserInputError,
)
from polymarket.errors import (
    TimeoutError as SDKTimeoutError,
)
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
from polymarket.models.perps.builders import (
    PerpsBuilderApproval,
    PerpsBuilderAttribution,
    PerpsBuilderEarningsPaginator,
    PerpsBuilderEarningsSummary,
)
from polymarket.models.perps.chases import PerpsChase, PerpsChaseAccepted
from polymarket.models.perps.credentials import PerpsCredentials
from polymarket.models.perps.events import (
    PerpsResyncEvent,
    PerpsSessionEvent,
)
from polymarket.models.perps.funds import PerpsDeposit, PerpsInternalTransfer, PerpsWithdrawal
from polymarket.models.perps.notifications import (
    PerpsNotificationEntry,
    PerpsNotificationsPaginator,
)
from polymarket.models.perps.orders import (
    PerpsBatchLeverageResult,
    PerpsCancelOrderErrorCode,
    PerpsCancelOrderRejection,
    PerpsCancelOrderResult,
    PerpsFill,
    PerpsLeverageUpdateRejection,
    PerpsLeverageUpdateUnknown,
    PerpsOrder,
    PerpsPostOrderAck,
    PerpsUpdateLeverageResult,
)
from polymarket.models.perps.position_snapshots import (
    PerpsPositionSnapshotFill,
    PerpsPositionSnapshots,
)
from polymarket.models.perps.requests import (
    DecimalInput,
    PerpsCancelRetryOptions,
    PerpsClientOrderTarget,
    PerpsLeverageUpdate,
    PerpsOrderRequest,
    PerpsOrderTarget,
    PerpsPositionTpSlTrigger,
    PerpsPositionTrailingStop,
    PerpsTpSlTrigger,
)
from polymarket.models.perps.results import (
    PerpsOrderPlacement,
    PerpsPlacedTpSlOrders,
)
from polymarket.models.perps.twaps import PerpsTwap, PerpsTwapAccepted
from polymarket.models.perps.types import (
    PerpsDepositStatus,
    PerpsPnlInterval,
    PerpsSortDirection,
    PerpsTimeInForce,
    PerpsWithdrawalStatus,
)
from polymarket.models.types import OrderSide
from polymarket.pagination import AsyncPaginator

_AUTH_TIMEOUT_S = 30.0
_ACK_TIMEOUT_S = 30.0
_MIN_AUTO_CANCEL_BUFFER_MS = 5_000
_QUEUE_SIZE = 1024
_CANCEL_RETRY_BASE_DELAY_S = 0.1
_CANCEL_RETRY_MAX_DELAY_S = 1.0

_CancelIdentifier = PerpsOrderTarget | PerpsClientOrderTarget
_CANCEL_RESULT_ADAPTER: TypeAdapter[PerpsCancelOrderResult] = TypeAdapter(PerpsCancelOrderResult)


class _EndSentinel:
    __slots__ = ()


_END = _EndSentinel()


@dataclass(slots=True)
class _EventWaiter:
    future: asyncio.Future[PerpsSessionEvent]
    predicate: Callable[[PerpsSessionEvent], bool]


class PerpsSession:
    """Experimental: This API may change in a breaking way in any release,
    including patch releases.

    An authenticated Perps account session.

    The session combines an order socket, a private account socket, and signed HTTP reads.
    Iterate over the session to receive
    :class:`~polymarket.models.perps.PerpsSessionEvent` updates.
    With ``include_builder_fills``, the same iterator includes receipts earned
    by the authenticated account. There is no initial receipt snapshot; after
    resync, reconcile with ``list_builder_earnings`` and deduplicate by earning ID.
    """

    def __init__(
        self,
        *,
        builder_attribution: str | PerpsBuilderAttribution | None = None,
        include_builder_fills: bool = False,
        owner_signer: LocalAccount | None = None,
        chain_id: int,
        credential: RetailCredential,
        rest_url: str,
        account_ws_url: str,
        order_ws_url: str,
        provisioned: bool = False,
        cancel_on_disconnect: bool = False,
        logger: logging.Logger | None = None,
        on_close: Callable[[PerpsSession], None] | None = None,
    ) -> None:
        if isinstance(builder_attribution, str):
            _builders.validate_address("builder_attribution", builder_attribution)
            self._builder_address: str | None = builder_attribution
            self._builder_attribution: PerpsBuilderAttribution | None = None
        else:
            self._builder_attribution = _builders.validate_attribution(builder_attribution)
            self._builder_address = (
                self._builder_attribution.address if self._builder_attribution else None
            )
        self._owner_signer = owner_signer
        self._include_builder_fills = include_builder_fills
        self._builder_consent_lock = asyncio.Lock()
        self._chain_id = chain_id
        if cancel_on_disconnect and not provisioned:
            raise UserInputError("cancel_on_disconnect requires a provisioned gateway")
        if provisioned and not order_ws_url.lower().startswith("wss://"):
            raise UserInputError("A provisioned gateway requires a secure WebSocket URL")
        self._credential = credential
        self._provisioned = provisioned
        self._closing: asyncio.Task[None] | None = None
        self._logger = logger or logging.getLogger("polymarket.perps.session")
        self._on_session_close = on_close
        self._api = AsyncTransport(
            base_url=rest_url,
            logger=logger,
            options=TransportOptions(event_hooks={"request": [credential.sign_request]}),
        )
        self._feed = RetailAccountFeed(
            account_ws_url,
            credential,
            builder_fills=include_builder_fills,
            publish=self._on_publication,
            resync=lambda reason: self._emit_event(PerpsResyncEvent(reason=reason)),
        )
        self._entry: PerpsOrderEntry
        if provisioned:
            self._entry = MarketMakerOrderEntry(
                order_ws_url,
                credential,
                signer=owner_signer,
                cancel_on_disconnect=cancel_on_disconnect,
                on_terminal=self._begin_close,
                on_disconnect=lambda: self._emit_event(PerpsResyncEvent(reason="reconnect")),
                api=self._api,
                account_ready=lambda: self._feed.ready and not self.closed,
            )
        else:
            self._entry = RetailOrderEntry(order_ws_url, credential)
        self._queue: asyncio.Queue[PerpsSessionEvent | _EndSentinel] = asyncio.Queue(
            maxsize=_QUEUE_SIZE
        )
        self._event_waiters: list[_EventWaiter] = []
        self._closed = False
        self._ended = False
        self._end_error: BaseException | None = None
        self._dropped_events = 0

    @property
    def builder_attribution(self) -> PerpsBuilderAttribution | None:
        """Experimental: builder terms resolved when opening the session or granting approval."""
        return self._builder_attribution

    async def approve_builder_fee(
        self,
        *,
        builder_address: str | None = None,
        max_fee_rate: Decimal | str,
    ) -> PerpsBuilderApproval:
        """Experimental: approve and adopt builder fees using the owner's signature.

        Requires an explicit maximum fee rate as a decimal fraction (``"0.0003"``
        is 3 basis points). The address defaults to the selected session builder.
        Approval is needed once and remains valid until revoked or replaced.
        Reads saved consent and increments its version, initially 1. After
        confirmation, refreshes the builder cap and adopts the lower of that
        cap and the confirmed maximum. If the refresh fails, saved consent has
        changed but session terms remain unchanged; the approval is not retried.
        A zero effective fee disables attribution while retaining the builder
        selection for a later approval.
        A zero rate revokes consent without fetching the cap.
        """
        async with self._builder_consent_lock:
            if builder_address is None:
                builder_address = self._builder_address
            if builder_address is None:
                raise UserInputError(
                    "A builder address is required when the session has no builder attribution"
                )
            _builders.validate_address("builder_address", builder_address)
            return await self._change_builder_consent(builder_address, max_fee_rate)

    async def revoke_builder_fee(self, builder_address: str | None = None) -> PerpsBuilderApproval:
        """Experimental: revoke consent and clear the matching session attribution.

        The address defaults to the active session builder. Only confirmation
        clears attribution; accepted orders retain their saved terms.
        Revocation remains available when the builder is inactive.
        """
        async with self._builder_consent_lock:
            if builder_address is None:
                builder_address = self._builder_address
            if builder_address is None:
                raise UserInputError(
                    "A builder address is required when the session has no active "
                    "builder attribution"
                )
            return await self._change_builder_consent(builder_address, "0")

    async def _change_builder_consent(
        self, builder_address: str, max_fee_rate: Decimal | str
    ) -> PerpsBuilderApproval:
        if self.closed:
            raise TransportError("Perps session is closed")
        if self._owner_signer is None:
            raise UserInputError("Builder approval requires a session opened by AsyncSecureClient")
        _builders.validate_address("builder_address", builder_address)
        rate = _builders.validate_fee_rate(max_fee_rate)
        previous = max(
            (
                a.approval_version
                for a in await self.fetch_builder_approvals(builder=builder_address)
                if a.builder.lower() == builder_address.lower()
            ),
            default=0,
        )
        approval_version = previous + 1
        if approval_version > 2**53 - 1:
            raise UserInputError("approval_version exceeds the supported range")
        approval = await _builders.approve_fee(
            self._api,
            signer=self._owner_signer,
            chain_id=self._chain_id,
            builder=builder_address,
            max_fee_rate=rate,
            approval_version=approval_version,
        )
        if approval.max_fee_rate == 0:
            if (
                self._builder_address is not None
                and self._builder_address.lower() == approval.builder.lower()
            ):
                self._builder_attribution = None
                self._builder_address = None
        else:
            status = await _builders.fetch_status(self._api, address=approval.builder)
            self._builder_address = approval.builder
            fee_rate = min(status.max_fee_rate, approval.max_fee_rate)
            self._builder_attribution = (
                PerpsBuilderAttribution(address=approval.builder, fee_rate=fee_rate)
                if fee_rate > 0
                else None
            )
        return approval

    async def fetch_builder_approvals(
        self, *, builder: str | None = None
    ) -> tuple[PerpsBuilderApproval, ...]:
        """Experimental: read this trader's consent, including revoked versions."""
        return await _builders.fetch_approvals(self._api, builder=builder)

    def list_builder_earnings(
        self,
        *,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        as_of_sequence: int | None = None,
    ) -> PerpsBuilderEarningsPaginator:
        """Experimental: paginate this builder account's receipts at a fixed snapshot.

        Every fetched page retains its snapshot, including empty pages. Use the
        snapshot's start, end, and as_of_sequence to reconcile a summary. Windows
        are at most 90 days; omitted bounds default to a seven-day window.
        """
        return _builders.list_earnings(
            self._api, start=start, end=end, as_of_sequence=as_of_sequence
        )

    async def fetch_builder_earnings_summary(
        self,
        *,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        as_of_sequence: int | None = None,
    ) -> PerpsBuilderEarningsSummary:
        """Experimental: totals for this builder account; approval count is current."""
        return await _builders.fetch_summary(
            self._api, start=start, end=end, as_of_sequence=as_of_sequence
        )

    @property
    def credentials(self) -> PerpsCredentials:
        """Delegated credentials backing this session."""
        return self._credential.credentials

    @property
    def closed(self) -> bool:
        """Whether the session has been closed."""
        return self._closed

    @property
    def dropped_events(self) -> int:
        """Number of events dropped because the consumer fell behind."""
        return self._dropped_events

    async def open(self) -> Self:
        """Connect and authenticate the session WebSocket."""
        if self._builder_address is not None and self._builder_attribution is None:
            status = await _builders.fetch_status(self._api, address=self._builder_address)
            approvals = await self.fetch_builder_approvals(builder=self._builder_address)
            approval = next(
                (a for a in approvals if a.builder.lower() == self._builder_address.lower()),
                None,
            )
            if not status.registered or not status.enabled or not status.admission_enabled:
                raise UserInputError("Builder attribution is not active for this builder address")
            fee_rate = min(status.max_fee_rate, approval.max_fee_rate if approval else Decimal(0))
            self._builder_attribution = (
                PerpsBuilderAttribution(address=self._builder_address, fee_rate=fee_rate)
                if fee_rate > 0
                else None
            )
        tasks = [
            asyncio.create_task(self._feed.connect()),
            asyncio.create_task(self._entry.connect()),
        ]
        try:
            await asyncio.gather(*tasks)
            if self._closed:
                raise self._end_error or TransportError("Perps session closed during setup")
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.close()
            raise
        return self

    async def close(self) -> None:
        """Close both sockets. Opted-in gateway orders are cancelled on intentional close too."""
        self._begin_close()
        assert self._closing is not None
        await asyncio.shield(self._closing)

    def _begin_close(self, error: Exception | None = None) -> None:
        if self._closed:
            return
        self._closed = True
        self._reject_event_waiters(error or TransportError("Perps session closed."))
        self._end(error)
        self._closing = asyncio.create_task(self._shutdown())

    async def _shutdown(self) -> None:
        await asyncio.gather(self._entry.close(), self._feed.close())
        await self._api.close()
        if self._on_session_close is not None:
            self._on_session_close(self)

    def __aiter__(self) -> Self:
        """Iterate authenticated Perps account events emitted by this session."""
        return self

    async def __anext__(self) -> PerpsSessionEvent:
        if self._ended and self._queue.empty():
            if self._end_error is not None:
                raise self._end_error
            raise StopAsyncIteration
        item = await self._queue.get()
        if isinstance(item, _EndSentinel):
            if self._end_error is not None:
                raise self._end_error
            raise StopAsyncIteration
        return item

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    @overload
    async def place_order(
        self,
        *,
        instrument_id: int,
        side: OrderSide,
        quantity: DecimalInput,
        time_in_force: Literal["gtd"],
        price: DecimalInput,
        gtd_expiry: datetime | int,
        post_only: bool = False,
        reduce_only: bool = False,
        client_order_id: str | None = None,
        take_profit: PerpsTpSlTrigger | None = None,
        stop_loss: PerpsTpSlTrigger | None = None,
        expires_at: datetime | int | None = None,
    ) -> PerpsOrderPlacement: ...
    @overload
    async def place_order(
        self,
        *,
        instrument_id: int,
        side: OrderSide,
        quantity: DecimalInput,
        time_in_force: Literal["gtc"],
        price: DecimalInput,
        post_only: bool = False,
        reduce_only: bool = False,
        client_order_id: str | None = None,
        take_profit: PerpsTpSlTrigger | None = None,
        stop_loss: PerpsTpSlTrigger | None = None,
        expires_at: datetime | int | None = None,
    ) -> PerpsOrderPlacement: ...
    @overload
    async def place_order(
        self,
        *,
        instrument_id: int,
        side: OrderSide,
        quantity: DecimalInput,
        time_in_force: Literal["ioc", "fok"],
        price: DecimalInput | None = None,
        reduce_only: bool = False,
        client_order_id: str | None = None,
        take_profit: PerpsTpSlTrigger | None = None,
        stop_loss: PerpsTpSlTrigger | None = None,
        expires_at: datetime | int | None = None,
    ) -> PerpsOrderPlacement: ...
    async def place_order(
        self,
        *,
        instrument_id: int,
        side: OrderSide,
        quantity: DecimalInput,
        time_in_force: PerpsTimeInForce,
        gtd_expiry: datetime | int | None = None,
        price: DecimalInput | None = None,
        post_only: bool = False,
        reduce_only: bool = False,
        client_order_id: str | None = None,
        take_profit: PerpsTpSlTrigger | None = None,
        stop_loss: PerpsTpSlTrigger | None = None,
        expires_at: datetime | int | None = None,
    ) -> PerpsOrderPlacement:
        """Place one order and resolve with its first orders update.

        ``gtc`` and ``gtd`` orders require ``price`` and may set ``post_only``; ``ioc`` and
        ``fok`` orders may omit ``price`` for market-style execution. Set
        ``reduce_only`` to prevent the order from increasing exposure. Pass
        ``take_profit`` and/or ``stop_loss`` to place reduce-only trigger orders
        together with the entry order. ``expires_at`` is an optional command
        expiration timestamp, accepted as ``datetime`` or epoch milliseconds.
        ``gtd_expiry`` controls the GTD order lifetime instead: an aware datetime
        or Unix-ms int, strictly future and at most 18446744073709 ms.
        When ``client_order_id`` is omitted, the session generates one for
        reliable private-order update correlation.
        """
        if time_in_force != "gtd" and gtd_expiry is not None:
            raise UserInputError("gtd_expiry is only supported for gtd orders")
        if time_in_force == "gtd":
            request = PerpsOrderRequest(
                instrument_id=instrument_id,
                side=side,
                quantity=quantity,
                time_in_force=time_in_force,
                price=cast(DecimalInput, price),
                gtd_expiry=cast(datetime | int, gtd_expiry),
                post_only=post_only,
                reduce_only=reduce_only,
                client_order_id=client_order_id,
            )
        elif time_in_force == "gtc":
            request = PerpsOrderRequest(
                instrument_id=instrument_id,
                side=side,
                quantity=quantity,
                time_in_force=time_in_force,
                price=cast(DecimalInput, price),
                post_only=post_only,
                reduce_only=reduce_only,
                client_order_id=client_order_id,
            )
        else:
            if post_only:
                raise UserInputError("post_only is only supported for gtc or gtd orders")
            request = PerpsOrderRequest(
                instrument_id=instrument_id,
                side=side,
                quantity=quantity,
                time_in_force=time_in_force,
                price=price,
                reduce_only=reduce_only,
                client_order_id=client_order_id,
            )
        if self.closed or not self._feed.ready:
            raise TransportError("Perps account feed is unavailable. Order was not sent.")
        return await place_perps_order(
            self,
            request,
            take_profit=take_profit,
            stop_loss=stop_loss,
            expires_at=expires_at,
        )

    async def post_orders(
        self,
        orders: Sequence[PerpsOrderRequest],
        *,
        expires_at: datetime | int | None = None,
    ) -> tuple[PerpsPostOrderAck, ...]:
        """Post one or more orders and return queue-entry acknowledgements.

        This is a low-level method; :meth:`place_order` is the common path when
        callers want to wait for the resulting order update. Check account state before
        resubmitting any order with status "unknown".
        """
        return await post_perps_orders(self, orders, expires_at=expires_at)

    async def place_position_tp_sl(
        self,
        *,
        instrument_id: int,
        take_profit: PerpsPositionTpSlTrigger | None = None,
        stop_loss: PerpsPositionTpSlTrigger | PerpsPositionTrailingStop | None = None,
        expires_at: datetime | int | None = None,
    ) -> PerpsPlacedTpSlOrders:
        """Protect the current position with take-profit/stop-loss triggers.

        The exit side is inferred from the open position; a flat position
        raises :class:`~polymarket.errors.UserInputError`. Provide
        ``take_profit``, ``stop_loss``, or both.
        Each trigger may set a positive ``quantity`` for a partial close; omit it
        to close the full position at trigger time. A partial fill leaves the
        other trigger armed while a same-side position remains.
        """
        if self.builder_attribution is not None:
            raise UserInputError("Position protection cannot carry builder attribution")
        if not self._provisioned and isinstance(stop_loss, PerpsPositionTrailingStop):
            portfolio = await self.fetch_portfolio()
            position = next(
                (
                    p
                    for p in portfolio.positions
                    if p.instrument_id == instrument_id and p.size != 0
                ),
                None,
            )
            if position is None:
                raise UserInputError("Position protection requires an open position")
            return await retail.trailing_protection(
                self._api, instrument_id, position.size < 0, take_profit, stop_loss, expires_at
            )
        return await place_perps_position_tp_sl(
            self,
            instrument_id=instrument_id,
            take_profit=take_profit,
            stop_loss=stop_loss,
            expires_at=expires_at,
        )

    @overload
    async def cancel_order(
        self,
        *,
        instrument_id: int,
        order_id: int,
        expires_at: datetime | int | None = None,
        retry: PerpsCancelRetryOptions | Literal[False] | None = None,
    ) -> PerpsCancelOrderResult: ...
    @overload
    async def cancel_order(
        self,
        *,
        instrument_id: int,
        client_order_id: str,
        expires_at: datetime | int | None = None,
        retry: PerpsCancelRetryOptions | Literal[False] | None = None,
    ) -> PerpsCancelOrderResult: ...
    async def cancel_order(
        self,
        *,
        instrument_id: int,
        order_id: int | None = None,
        client_order_id: str | None = None,
        expires_at: datetime | int | None = None,
        retry: PerpsCancelRetryOptions | Literal[False] | None = None,
    ) -> PerpsCancelOrderResult:
        """Cancel one order. Reconcile an unknown outcome before retrying."""
        if order_id is not None and client_order_id is None:
            return (
                await self.cancel_orders(
                    orders=[PerpsOrderTarget(instrument_id, order_id)],
                    expires_at=expires_at,
                    retry=retry,
                )
            )[0]
        if client_order_id is not None and order_id is None:
            return (
                await self.cancel_orders(
                    orders=[PerpsClientOrderTarget(instrument_id, client_order_id)],
                    expires_at=expires_at,
                    retry=retry,
                )
            )[0]
        raise UserInputError("Provide exactly one of order_id and client_order_id")

    async def cancel_orders(
        self,
        *,
        orders: Sequence[PerpsOrderTarget] | Sequence[PerpsClientOrderTarget],
        expires_at: datetime | int | None = None,
        retry: PerpsCancelRetryOptions | Literal[False] | None = None,
    ) -> tuple[PerpsCancelOrderResult, ...]:
        """Cancel across instruments using one selector kind, preserving result order.

        Only order_in_flight rejections are retried. Reconcile unknown outcomes first.
        """
        if not orders or not all(
            type(target) in (PerpsOrderTarget, PerpsClientOrderTarget)
            and type(target) is type(orders[0])
            for target in orders
        ):
            raise UserInputError("orders must contain one or more targets of the same kind")

        def build_op(items: Sequence[PerpsOrderTarget | PerpsClientOrderTarget]) -> list[Any]:
            if isinstance(items[0], PerpsOrderTarget):
                return [
                    "cancelOrders",
                    [
                        {"iid": v.instrument_id, "oid": str(v.order_id)}
                        for v in items
                        if isinstance(v, PerpsOrderTarget)
                    ],
                ]
            return [
                "cancelOrdersCOID",
                [
                    {"iid": v.instrument_id, "coid": v.client_order_id}
                    for v in items
                    if isinstance(v, PerpsClientOrderTarget)
                ],
            ]

        return await self._cancel_orders_with_retry(
            orders,
            build_op=build_op,
            expires_at_ms=to_epoch_ms("expires_at", expires_at),
            retry=retry,
        )

    async def _cancel_orders_with_retry(
        self,
        identifiers: Sequence[_CancelIdentifier],
        *,
        build_op: Callable[[Sequence[_CancelIdentifier]], list[Any]],
        expires_at_ms: int | None,
        retry: PerpsCancelRetryOptions | Literal[False] | None,
    ) -> tuple[PerpsCancelOrderResult, ...]:
        if retry is False:
            max_attempts = 1
            retry_deadline = float("inf")
        else:
            if retry is None:
                retry = PerpsCancelRetryOptions()
            elif not isinstance(retry, PerpsCancelRetryOptions):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise UserInputError("retry must be PerpsCancelRetryOptions, False, or None")
            max_attempts = retry.max_attempts
            retry_deadline = asyncio.get_running_loop().time() + retry.max_elapsed_s

        final_results: list[PerpsCancelOrderResult | None] = [None] * len(identifiers)
        pending = list(enumerate(identifiers))
        attempts = 0

        while pending:
            if attempts > 0:
                delay_s = jittered_backoff(
                    attempts - 1,
                    base_s=_CANCEL_RETRY_BASE_DELAY_S,
                    max_s=_CANCEL_RETRY_MAX_DELAY_S,
                )
                remaining_s = _remaining_cancel_retry_s(retry_deadline, expires_at_ms=expires_at_ms)
                if remaining_s <= 0 or delay_s >= remaining_s:
                    break
                await asyncio.sleep(delay_s)
                if _remaining_cancel_retry_s(retry_deadline, expires_at_ms=expires_at_ms) <= 0:
                    break

            try:
                attempt_results = await self._send_signed_command(
                    build_op([identifier for _, identifier in pending]),
                    parse=_parse_cancel_results,
                    timeout_message="Perps cancel order response timed out.",
                    expires_at=expires_at_ms,
                )
                if (
                    len(attempt_results) == 1
                    and isinstance(attempt_results[0], PerpsCancelOrderRejection)
                    and attempt_results[0].order_id is None
                    and attempt_results[0].client_order_id is None
                ):
                    raise RequestRejectedError(attempt_results[0].error, status=200)
                if len(attempt_results) != len(pending):
                    raise UnexpectedResponseError(
                        "Perps cancel response did not include one result per requested order."
                    )
                for (_, identifier), result in zip(pending, attempt_results, strict=True):
                    received_id = (
                        result.order_id
                        if isinstance(identifier, PerpsOrderTarget)
                        else result.client_order_id
                    )
                    expected_id = (
                        identifier.order_id
                        if isinstance(identifier, PerpsOrderTarget)
                        else identifier.client_order_id
                    )
                    if received_id is not None and received_id != expected_id:
                        raise UnexpectedResponseError(
                            "Perps cancel response identifier did not match the requested order."
                        )
            except Exception as error:
                if attempts == 0:
                    raise
                raise PerpsCancelRetryError(
                    "Perps cancellation retry failed.",
                    results=tuple(cast(PerpsCancelOrderResult, result) for result in final_results),
                    pending_indexes=tuple(index for index, _ in pending),
                ) from error

            attempts += 1
            retryable: list[tuple[int, _CancelIdentifier]] = []
            for (result_index, identifier), result in zip(pending, attempt_results, strict=True):
                final_results[result_index] = result
                if (
                    attempts < max_attempts
                    and isinstance(result, PerpsCancelOrderRejection)
                    and result.error == PerpsCancelOrderErrorCode.ORDER_IN_FLIGHT
                ):
                    retryable.append((result_index, identifier))
            pending = retryable

        resolved: list[PerpsCancelOrderResult] = []
        for result in final_results:
            if result is None:
                raise RuntimeError("expected a final Perps cancel order result")
            resolved.append(result)
        return tuple(resolved)

    async def cancel_all_orders(
        self,
        *,
        instrument_id: int | None = None,
        expires_at: datetime | int | None = None,
    ) -> None:
        """Cancel all open Perps orders for the session account.

        Omit ``instrument_id`` to cancel open orders across all instruments.
        The request returns once accepted; individual orders can still race with
        fills or other cancels.
        """
        op = cancel_all_orders_op(instrument_id=instrument_id)
        await self._send_signed_command(
            op,
            parse=_parse_session_ack,
            timeout_message="Cancel-all timed out",
            expires_at=expires_at,
        )

    async def create_chase(
        self,
        *,
        instrument_id: int,
        side: OrderSide,
        quantity: DecimalInput,
        limit_price: DecimalInput | None = None,
        max_distance: DecimalInput | None = None,
        max_distance_bps: int | None = None,
        post_only: bool = True,
        reduce_only: bool = False,
        client_order_id: str | None = None,
        expires_at: datetime | int | None = None,
    ) -> PerpsChaseAccepted:
        """Start a chase at the best price on its own side of the book.

        Post-only defaults to true. Zero or omitted price/distance bounds are
        unset; basis-point distance is 1..1000 or omitted, and cannot combine
        with positive absolute distance. Market/account checks remain authoritative.
        Retain client_order_id to reconcile an uncertain submission with active
        chases and order history before creating again. No automatic retry occurs.
        expires_at is a command deadline, not the chase lifetime.
        """
        args = _chases.chase_arguments(
            instrument_id=instrument_id,
            side=side,
            quantity=quantity,
            limit_price=limit_price,
            max_distance=max_distance,
            max_distance_bps=max_distance_bps,
            post_only=post_only,
            reduce_only=reduce_only,
            client_order_id=client_order_id,
        )
        args["coid"] = args.pop("c", None) or secrets.token_hex(16)
        result = await self._entry.parent(
            self._api, "place_chase", args, to_epoch_ms("expires_at", expires_at)
        )
        return PerpsChaseAccepted.parse_response(
            {"status": "ok", "chid": result["parent_id"], "ts": result.get("ts")}
        )

    async def fetch_chases(self) -> tuple[PerpsChase, ...]:
        """Fetch running chases in ascending identity order without pagination.

        Ended chases are absent. Closing this session does not cancel the chases.
        """
        return PerpsChase.parse_response_list(await self._api.get_json("/v1/account/chases"))

    async def cancel_chase(
        self, *, chase_id: int, expires_at: datetime | int | None = None
    ) -> None:
        """End a chase and cancel its resting child; completed fills remain.

        Cancelling or modifying the locked child directly is rejected. Cancellation
        of an unknown, ended or foreign chase is rejected. No automatic retry occurs.
        """
        parent = await retail.parent(self._api, "chase", chase_id)
        await self._entry.parent(
            self._api,
            "cancel_chase",
            {"market_id": parent["market"], "parent_id": str(chase_id)},
            to_epoch_ms("expires_at", expires_at),
        )

    async def create_twap(
        self,
        *,
        instrument_id: int,
        side: OrderSide,
        quantity: DecimalInput,
        duration_ms: int,
        interval_ms: int | None = None,
        randomize: bool = False,
        slippage_bps: int = 0,
        min_price: DecimalInput | None = None,
        max_price: DecimalInput | None = None,
        reduce_only: bool = False,
        client_order_id: str | None = None,
        expires_at: datetime | int | None = None,
    ) -> PerpsTwapAccepted:
        """Start a server-managed TWAP lasting five minutes to 24 hours.

        Omit ``interval_ms`` or pass zero for derived cadence. Otherwise use
        at least 30000 ms and an exact divisor of ``duration_ms``. Randomization
        defaults off; enabling it jitters slice sizes by up to 20 percent.
        Zero slippage uses the venue default of 300 bps. Omitted or zero bounds
        are unset. Retain ``client_order_id`` and reconcile uncertain submissions
        with ``fetch_twaps`` before another create. No automatic retry occurs.
        ``expires_at`` is a command deadline, not the run's end time.
        """
        args = _twaps.twap_arguments(
            instrument_id=instrument_id,
            side=side,
            quantity=quantity,
            duration_ms=duration_ms,
            interval_ms=interval_ms,
            randomize=randomize,
            slippage_bps=slippage_bps,
            min_price=min_price,
            max_price=max_price,
            reduce_only=reduce_only,
            client_order_id=client_order_id,
        )
        m = await retail.instrument(self._api, instrument_id)
        data = {
            "market_id": instrument_id,
            "client_order_id": client_order_id or secrets.token_hex(16),
            "side": "buy" if side == "BUY" else "sell",
            "total_lots": retail.units(args["qty"], m.quantity_decimals, 2**64 - 1),
            "duration_ns": str(duration_ms * 1_000_000),
            "slip_bps": slippage_bps,
            "reduce_only": reduce_only,
            "randomize": randomize,
        }
        if interval_ms is not None:
            data["interval_ns"] = str(interval_ms * 1_000_000)
        for key in ("min_px", "max_px"):
            if key in args:
                data["min_price_ticks" if key == "min_px" else "max_price_ticks"] = retail.units(
                    args[key], m.price_decimals, 2**63 - 1
                )
        result = await self._entry.parent(
            self._api, "place_twap", data, to_epoch_ms("expires_at", expires_at)
        )
        return PerpsTwapAccepted.parse_response(
            {"status": "ok", "twid": result["parent_id"], "ts": result.get("ts")}
        )

    async def fetch_twaps(self) -> tuple[PerpsTwap, ...]:
        """Fetch active TWAP runs."""
        return await retail.active_twaps(self._api)

    async def _control_twap(
        self,
        twap_id: int,
        action: Literal["pause", "resume", "cancel"],
        expires_at: datetime | int | None,
    ) -> None:
        operation, body = await retail.twap_control(self._api, twap_id, action)
        await self._entry.parent(self._api, operation, body, to_epoch_ms("expires_at", expires_at))

    async def pause_twap(self, *, twap_id: int, expires_at: datetime | int | None = None) -> None:
        """Pause an active TWAP."""
        await self._control_twap(twap_id, "pause", expires_at)

    async def resume_twap(self, *, twap_id: int, expires_at: datetime | int | None = None) -> None:
        """Resume an active TWAP."""
        await self._control_twap(twap_id, "resume", expires_at)

    async def cancel_twap(self, *, twap_id: int, expires_at: datetime | int | None = None) -> None:
        """Cancel an active TWAP."""
        await self._control_twap(twap_id, "cancel", expires_at)

    @overload
    async def arm_auto_cancel(
        self, *, cancel_at: datetime | int, expires_at: datetime | int | None = None
    ) -> None: ...

    @overload
    async def arm_auto_cancel(
        self, *, ttl_ms: int, expires_at: datetime | int | None = None
    ) -> None: ...

    async def arm_auto_cancel(
        self,
        *,
        cancel_at: datetime | int | None = None,
        ttl_ms: int | None = None,
        expires_at: datetime | int | None = None,
    ) -> None:
        """Arm the auto-cancel switch that cancels all open Perps orders at
        the requested deadline. Supply cancel_at, or use ttl_ms (1,000 to 60,000)
        on a provisioned account. Repeating ttl_ms refreshes the relative lease.

        The switch is one-shot: once it fires and open orders are cancelled,
        the schedule clears itself and orders placed afterwards are
        unprotected, so re-arm periodically to keep protection active. Arming
        again replaces the previous schedule, and ``cancel_at`` must be at
        least five seconds in the future. Accounts may only trigger
        auto-cancel a limited number of times per UTC day; use
        :meth:`fetch_auto_cancel_status` to inspect the limit, today's
        trigger count, and when the counter resets.

        Keep a 60-second dead man's switch alive by re-arming every 20
        seconds::

            while trading:
                await session.arm_auto_cancel(
                    cancel_at=datetime.now(timezone.utc) + timedelta(seconds=60)
                )
                await asyncio.sleep(20)
            await session.disarm_auto_cancel()

        Raises :class:`polymarket.AutoCancelDailyLimitError` when the daily
        trigger limit has been reached.
        """
        if self.closed:
            raise TransportError("Perps session is closed")
        if ttl_ms is not None:
            if cancel_at is not None or not self._provisioned:
                raise UserInputError("ttl_ms requires a provisioned gateway and excludes cancel_at")
            if type(ttl_ms) is not int or not 1000 <= ttl_ms <= 60000:
                raise UserInputError("ttl_ms must be an integer between 1000 and 60000")
            retail.receipt(
                await self._api.patch_json(
                    "/v2/account/lease",
                    json={
                        "mode": "relative",
                        "ttl_ns": str(ttl_ms * 1_000_000),
                        **retail.deadline(expires_at),
                    },
                )
            )
            return
        cancel_at_ms = to_epoch_ms("cancel_at", cancel_at)
        if cancel_at_ms is None or cancel_at_ms < now_ms() + _MIN_AUTO_CANCEL_BUFFER_MS:
            raise UserInputError("cancel_at must be at least 5 seconds in the future.")
        try:
            retail.receipt(
                await self._api.patch_json(
                    "/v2/account/lease",
                    json={"mode": "absolute", "time": cancel_at_ms, **retail.deadline(expires_at)},
                )
            )
        except RequestRejectedError as error:
            if str(error) == "auto_cancel_daily_limit_reached":
                raise AutoCancelDailyLimitError(
                    "Auto-cancel daily trigger limit reached.",
                    status=error.status,
                    retry_after=error.retry_after,
                ) from error
            raise

    async def disarm_auto_cancel(self, *, expires_at: datetime | int | None = None) -> None:
        """Disarm the auto-cancel schedule without triggering it.

        Disarming is always allowed, even when the daily trigger limit has
        been reached.
        """
        if self.closed:
            raise TransportError("Perps session is closed")
        retail.receipt(
            await self._api.patch_json(
                "/v2/account/lease",
                json={"mode": "absolute", "time": 0, **retail.deadline(expires_at)},
            )
        )

    async def update_leverage(
        self, *, instrument_id: int, leverage: int, cross_margin: bool
    ) -> PerpsUpdateLeverageResult:
        """Update leverage and margin mode for an instrument."""
        op = update_leverage_op(
            instrument_id=instrument_id, leverage=leverage, cross_margin=cross_margin
        )
        return await self._send_signed_command(
            op,
            parse=PerpsUpdateLeverageResult.parse_response,
            timeout_message="Perps update leverage response timed out.",
        )

    async def update_leverages(
        self, updates: Sequence[PerpsLeverageUpdate]
    ) -> tuple[PerpsBatchLeverageResult, ...]:
        """Update leverage for 1–100 unique instruments in request order.

        Reconcile any unknown outcomes before retrying. Per-instrument rejections
        are returned as data. In particular, ``internal_error`` means whether
        that instrument's update was applied is unknown. Whole-request and
        transport failures raise the normal SDK errors.
        """
        items = tuple(updates)
        op = update_leverages_op(items)
        expected_instrument_ids = tuple(update.instrument_id for update in items)
        results = await self._send_signed_command(
            op,
            parse=lambda data: _parse_batch_leverage_results(
                data, expected_instrument_ids=expected_instrument_ids
            ),
            timeout_message="Perps batch leverage response timed out.",
        )
        return tuple(results)

    async def update_margin(self, *, instrument_id: int, amount: DecimalInput) -> None:
        """Adjust isolated margin for an instrument position.

        Positive amounts add margin; negative amounts remove it.
        """
        op = update_margin_op(instrument_id=instrument_id, amount=amount)
        await self._send_signed_command(
            op,
            parse=_parse_session_ack,
            timeout_message="Perps update margin response timed out.",
        )

    async def fetch_balances(self) -> tuple[PerpsBalance, ...]:
        """Fetch current Perps balances for the session account."""
        return await _account.fetch_balances(self._api)

    async def fetch_position_snapshots(
        self,
        *,
        active_instrument_ids: Sequence[int] = (),
        history_fills: Sequence[PerpsPositionSnapshotFill] = (),
    ) -> PerpsPositionSnapshots:
        """Fetch snapshots for this session's authenticated account.

        Owner-only leverage and PnL percentage remain None when historical
        values are unavailable. No pagination or retries of item statuses.
        Experimental: may change in breaking ways, including patch releases.
        """
        if self._owner_signer is None:
            raise RuntimeError("Missing Perps owner")
        return await _position_snapshots.fetch_position_snapshots(
            self._api,
            address=self._owner_signer.address,
            active_instrument_ids=active_instrument_ids,
            history_fills=history_fills,
        )

    async def fetch_portfolio(self) -> PerpsPortfolio:
        """Fetch the current Perps portfolio for the session account."""
        return await _account.fetch_portfolio(self._api)

    async def fetch_stats(self) -> PerpsAccountStats:
        """Fetch account-level Perps statistics for the session account."""
        return await _account.fetch_stats(self._api)

    async def fetch_account_config(
        self, *, instrument_id: int | None = None
    ) -> tuple[PerpsAccountConfig, ...]:
        """Fetch Perps account configuration, optionally filtered by instrument."""
        return await _account.fetch_account_config(self._api, instrument_id=instrument_id)

    async def fetch_auto_cancel_status(self) -> PerpsAutoCancelStatus:
        """Fetch the auto-cancel status for the session account.

        Includes the armed deadline, today's trigger count, the daily trigger
        limit, and when the daily counter resets.
        """
        return await _account.fetch_auto_cancel_status(self._api)

    async def fetch_open_orders(
        self, *, instrument_id: int | None = None
    ) -> tuple[PerpsOrder, ...]:
        """Fetch currently open Perps orders, optionally filtered by instrument."""
        return await _account.fetch_open_orders(self._api, instrument_id=instrument_id)

    async def fetch_orders(
        self,
        *,
        order_id: int | None = None,
        client_order_id: str | None = None,
        instrument_id: int | None = None,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
    ) -> tuple[PerpsOrder, ...]:
        """Fetch Perps orders for the session account."""
        return await _account.fetch_orders(
            self._api,
            order_id=order_id,
            client_order_id=client_order_id,
            instrument_id=instrument_id,
            start=start,
            end=end,
        )

    def list_fills(
        self,
        *,
        instrument_id: int | None = None,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        sort: PerpsSortDirection | None = None,
        cursor: str | None = None,
    ) -> AsyncPaginator[PerpsFill]:
        """List Perps fills for the session account.

        Fills are returned newest first by default; pass ``sort="asc"`` for
        oldest first. ``cursor`` resumes from an opaque page cursor returned
        by a previous page.
        ``instrument_id`` filters every page to that instrument, including
        cursor resumes. Fill ``adl`` marks auto-deleveraging; optional
        ``liquidation_details.mark`` is separate from the accounting fill price.
        """
        return _account.list_fills(
            self._api, instrument_id=instrument_id, start=start, end=end, sort=sort, cursor=cursor
        )

    def list_funding_payments(
        self,
        *,
        start_period: int = 0,
        end_period: int = 2**64 - 1,
        instrument_id: int | None = None,
        page_size: int = 100,
        cursor: str | None = None,
    ) -> AsyncPaginator[PerpsFundingPeriodPayment]:
        """List account payments by inclusive funding period ID."""
        return _account.list_funding_payments(
            self._api,
            start_period=start_period,
            end_period=end_period,
            instrument_id=instrument_id,
            page_size=page_size,
            cursor=cursor,
        )

    def list_deposits(
        self,
        *,
        deposit_status: PerpsDepositStatus | None = None,
        hash: str | None = None,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        cursor: str | None = None,
    ) -> AsyncPaginator[PerpsDeposit]:
        """List Perps deposits for the session account.

        Resume with the cursor returned by the previous page.
        """
        return _account.list_deposits(
            self._api, deposit_status=deposit_status, hash=hash, start=start, end=end, cursor=cursor
        )

    def list_withdrawals(
        self,
        *,
        withdrawal_status: PerpsWithdrawalStatus | None = None,
        hash: str | None = None,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        cursor: str | None = None,
    ) -> AsyncPaginator[PerpsWithdrawal]:
        """List Perps withdrawals for the session account.

        Resume with the cursor returned by the previous page.
        """
        return _account.list_withdrawals(
            self._api,
            withdrawal_status=withdrawal_status,
            hash=hash,
            start=start,
            end=end,
        )

    def list_internal_transfers(
        self,
        *,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        cursor: str | None = None,
    ) -> AsyncPaginator[PerpsInternalTransfer]:
        """List settled internal transfers, newest first, for this account.

        Defaults to the past 90 days. Time bounds accept datetimes or epoch
        milliseconds. A cursor resumes its saved bounds. Overlapping records
        are deduplicated by transfer ID; ``UnexpectedResponseError`` is raised
        if a full millisecond cannot be paged without risking omitted records.
        """
        return _account.list_internal_transfers(self._api, start=start, end=end, cursor=cursor)

    def list_notifications(
        self,
        *,
        since_seq: int | None = None,
        limit: int | None = None,
    ) -> PerpsNotificationsPaginator:
        """List notifications for the session account, newest first.

        Each page also reports the account's ``unread`` count and the
        ``durable_source_seq`` high-water mark. After a ``resync`` session
        event or a reconnect, pass ``since_seq`` to backfill missed
        notifications: anchor it at the sequence of the last notification
        event processed before the gap and retry until ``durable_source_seq``
        reaches the catch-up target, deduplicating merged results by
        notification id. Follow-up pages keep the same ``since_seq`` bound
        automatically.
        """
        return _account.list_notifications(self._api, since_seq=since_seq, limit=limit)

    async def mark_notifications_read(
        self,
        *,
        ids: Sequence[str] | None = None,
        up_to: PerpsNotificationEntry | None = None,
    ) -> None:
        """Mark notifications read, by ids or up to a notification entry.

        Provide exactly one of ``ids`` or ``up_to``. ``up_to`` marks that
        entry and every earlier notification read, inclusive. Read state is
        account-scoped: only the session account's notifications can be
        marked read.
        """
        await _account.mark_notifications_read(self._api, ids=ids, up_to=up_to)

    def list_equity_history(
        self,
        *,
        interval: PerpsPnlInterval | None = None,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        cursor: str | None = None,
    ) -> AsyncPaginator[PerpsEquityPoint]:
        """List Perps equity history at the requested interval."""
        return _account.list_equity_history(
            self._api, interval=interval, start=start, end=end, cursor=cursor
        )

    def list_pnl_history(
        self,
        *,
        interval: PerpsPnlInterval | None = None,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        cursor: str | None = None,
    ) -> AsyncPaginator[PerpsPnlPoint]:
        """List Perps profit-and-loss history at the requested interval."""
        return _account.list_pnl_history(
            self._api, interval=interval, start=start, end=end, cursor=cursor
        )

    def _on_publication(self, frame: dict[str, Any]) -> None:
        for event in account_events(frame):
            self._emit_event(event)

    async def _send_create_orders(
        self,
        rows: list[RawPerpsOrder],
        *,
        group: Literal["order", "position"] | None,
        batch: bool = False,
        expires_at: datetime | int | None,
    ) -> list[PerpsPostOrderAck]:
        op = create_orders_op(rows, group=group)

        def parse(data: object) -> list[PerpsPostOrderAck]:
            acks = _parse_post_order_acks(data)
            if group == "order" and len(acks) == 1 and acks[0].status == "ok":
                parent = cast("list[dict[str, Any]]", data)[0]
                leg_ids: object = parent.get("leg_ids")
                if (
                    not isinstance(leg_ids, list)
                    or len(cast("list[object]", leg_ids)) != len(rows) - 1
                ):
                    raise UnexpectedResponseError("Incomplete attached Perps protection receipt")
                return [
                    *acks,
                    *(
                        PerpsPostOrderAck.parse_response({"status": "ok", "oid": oid})
                        for oid in cast("list[object]", leg_ids)
                    ),
                ]
            return acks

        acks = await self._send_signed_command(
            op,
            parse=parse,
            timeout_message="Perps post order acknowledgement timed out.",
            batch=batch,
            expires_at=expires_at,
        )
        if not acks:
            raise TransportError("Perps session unexpected response.")
        return acks

    async def _send_signed_command(
        self,
        op: list[Any],
        *,
        parse: Callable[[object], Any],
        timeout_message: str,
        batch: bool = False,
        expires_at: datetime | int | None = None,
    ) -> Any:
        if self.closed:
            raise TransportError("Perps session is closed")
        raw = await self._entry.post(
            to_command_body_op(op), to_epoch_ms("expires_at", expires_at), batch=batch
        )
        try:
            return parse(raw)
        except (ValueError, KeyError, TypeError) as error:
            raise UnexpectedResponseError(
                "Perps command returned an unexpected response"
            ) from error

    def _create_event_waiter(self, predicate: Callable[[PerpsSessionEvent], bool]) -> _EventWaiter:
        future: asyncio.Future[PerpsSessionEvent] = asyncio.get_running_loop().create_future()
        waiter = _EventWaiter(future=future, predicate=predicate)
        self._event_waiters.append(waiter)
        return waiter

    async def _wait_for_event(
        self,
        waiter: _EventWaiter,
        *,
        timeout_s: float,
    ) -> PerpsSessionEvent:
        try:
            return await asyncio.wait_for(waiter.future, timeout=timeout_s)
        except TimeoutError as error:
            raise SDKTimeoutError("Perps event wait timed out.") from error

    def _remove_event_waiter(self, waiter: _EventWaiter) -> None:
        with contextlib.suppress(ValueError):
            self._event_waiters.remove(waiter)
        if not waiter.future.done():
            waiter.future.cancel()
            return
        with contextlib.suppress(asyncio.CancelledError):
            waiter.future.exception()

    def _emit_event(self, event: PerpsSessionEvent) -> None:
        for waiter in tuple(self._event_waiters):
            try:
                matched = waiter.predicate(event)
            except Exception as exc:
                if not waiter.future.done():
                    waiter.future.set_exception(exc)
                continue
            if matched and not waiter.future.done():
                waiter.future.set_result(event)
        self._push(event)

    def _push(self, event: PerpsSessionEvent) -> None:
        if self._ended:
            return
        try:
            self._queue.put_nowait(event)
            return
        except asyncio.QueueFull:
            pass
        try:
            self._queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        else:
            self._dropped_events += 1
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._dropped_events += 1

    def _end(self, error: BaseException | None = None) -> None:
        if self._ended:
            return
        self._ended = True
        self._end_error = error
        try:
            self._queue.put_nowait(_END)
            return
        except asyncio.QueueFull:
            pass
        with contextlib.suppress(asyncio.QueueEmpty):
            self._queue.get_nowait()
        self._queue.put_nowait(_END)

    def _reject_event_waiters(self, error: BaseException) -> None:
        for waiter in tuple(self._event_waiters):
            if not waiter.future.done():
                waiter.future.set_exception(error)
        self._event_waiters.clear()


def _parse_session_ack(data: object) -> None:
    entries: list[object] = cast("list[object]", data) if isinstance(data, list) else [data]
    if not entries:
        raise ValueError("empty Perps session acknowledgement")
    for entry in entries:
        ack = cast("dict[str, Any]", entry) if isinstance(entry, dict) else None
        if ack is None or ack.get("status") not in ("ok", "err"):
            raise ValueError("invalid Perps session acknowledgement")
    for entry in entries:
        error = _error_ack(entry)
        if error is not None:
            raise RequestRejectedError(error, status=200)
    return None


def _parse_post_order_acks(data: object) -> list[PerpsPostOrderAck]:
    if not isinstance(data, list):
        raise ValueError("expected a list of Perps post order acknowledgements")
    return [PerpsPostOrderAck.parse_response(item) for item in cast("list[object]", data)]


def _parse_cancel_results(data: object) -> list[PerpsCancelOrderResult]:
    if not isinstance(data, list):
        raise UnexpectedResponseError(
            "Perps cancel order results response did not match expected shape"
        )
    try:
        return [_CANCEL_RESULT_ADAPTER.validate_python(item) for item in cast("list[object]", data)]
    except ValidationError as error:
        raise UnexpectedResponseError(
            "Perps cancel order result response did not match expected shape"
        ) from error


def _remaining_cancel_retry_s(retry_deadline: float, *, expires_at_ms: int | None) -> float:
    remaining_s = retry_deadline - asyncio.get_running_loop().time()
    if expires_at_ms is not None:
        remaining_s = min(remaining_s, (expires_at_ms - now_ms()) / 1_000)
    return remaining_s


def _parse_batch_leverage_results(
    data: object, *, expected_instrument_ids: tuple[int, ...]
) -> list[PerpsBatchLeverageResult]:
    if not isinstance(data, list) or not data:
        raise ValueError("expected a non-empty list of Perps batch leverage results")

    entries = cast("list[object]", data)
    first = cast("dict[str, Any]", entries[0]) if isinstance(entries[0], dict) else None
    if first is not None and first.get("status") == "err" and "instrument_id" not in first:
        raise RequestRejectedError(
            _error_ack(first) or "Perps batch leverage request was rejected.", status=200
        )
    if len(entries) != len(expected_instrument_ids):
        raise ValueError("Perps batch leverage response length did not match the request")

    results: list[PerpsBatchLeverageResult] = []
    for entry in entries:
        wire = cast("dict[str, Any]", entry) if isinstance(entry, dict) else None
        if wire is None:
            raise ValueError("invalid Perps batch leverage result")
        instrument_id = wire.get("instrument_id")
        if type(instrument_id) is not int or not 0 <= instrument_id <= 2**32 - 1:
            raise ValueError("invalid Perps batch leverage instrument id")
        if wire.get("status") == "ok":
            leverage = wire.get("leverage")
            if type(leverage) is not int or not 1 <= leverage <= 2**32 - 1:
                raise ValueError("invalid Perps batch leverage value")
            if not isinstance(wire.get("cross"), bool):
                raise ValueError("invalid Perps batch leverage margin mode")
            results.append(PerpsUpdateLeverageResult.parse_response(wire))
        elif wire.get("status") == "err":
            results.append(PerpsLeverageUpdateRejection.parse_response(wire))
        elif wire.get("status") == "unknown":
            results.append(PerpsLeverageUpdateUnknown.parse_response(wire))
        else:
            raise ValueError("invalid Perps batch leverage result status")

    returned_instrument_ids = tuple(result.instrument_id for result in results)
    if returned_instrument_ids != expected_instrument_ids:
        raise ValueError("Perps batch leverage response order did not match the request")
    return results


def _error_ack(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    ack = cast("dict[str, Any]", value)
    if ack.get("status") != "err":
        return None
    error = ack.get("error")
    return str(error) if isinstance(error, str) and error else "Perps command failed."


__all__ = ["PerpsSession"]

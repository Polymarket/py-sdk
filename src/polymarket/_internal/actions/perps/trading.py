"""Perps trading workflows and command construction.

Signed commands are positional tuples (the signed form); the WebSocket frame
body carries an equivalent keyed form. Both are produced here so the session
can sign one and send the other.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from polymarket.errors import (
    PerpsPartialProtectionError,
    PerpsProtectionUnknownError,
    RequestRejectedError,
    TransportError,
    UnexpectedResponseError,
    UserInputError,
)
from polymarket.errors import TimeoutError as SDKTimeoutError
from polymarket.models.perps.builders import PerpsBuilderAttribution
from polymarket.models.perps.events import PerpsOrderEvent, PerpsSessionEvent
from polymarket.models.perps.orders import PerpsOrder, PerpsPostOrderAck
from polymarket.models.perps.requests import (
    DecimalInput,
    PerpsLeverageUpdate,
    PerpsOrderRequest,
    PerpsPositionTpSlTrigger,
    PerpsPositionTrailingStop,
    PerpsTpSlTrigger,
    to_decimal_string,
    to_position_tp_sl_quantity,
    validate_client_order_id,
    validate_gtd_expiry,
)
from polymarket.models.perps.results import (
    PerpsOrderPlacement,
    PerpsPlacedTpSlOrder,
    PerpsPlacedTpSlOrders,
)
from polymarket.models.perps.types import PerpsOrderId, PerpsTpSlKind, PerpsTpSlScope

if TYPE_CHECKING:
    from polymarket._internal.perps_session import PerpsSession

# Purposefully generous: backend order updates are expected in the ~100ms range.
_ORDER_PLACEMENT_UPDATE_TIMEOUT_S = 2.0

RawPerpsOrder = list[Any]
"""Positional order row: [iid, buy, price?, qty, tif?, post_only, reduce_only?,
client_order_id?, trigger?, gtd_expiry?, builder?]. ``None`` holes are compacted before signing."""


async def place_order(
    session: PerpsSession,
    request: PerpsOrderRequest,
    *,
    take_profit: PerpsTpSlTrigger | None,
    stop_loss: PerpsTpSlTrigger | None,
    expires_at: datetime | int | None,
) -> PerpsOrderPlacement:
    if take_profit is not None and not isinstance(take_profit, PerpsTpSlTrigger):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise UserInputError("take_profit requires a fixed-price trigger")
    if stop_loss is not None and not isinstance(stop_loss, PerpsTpSlTrigger):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise UserInputError("stop_loss requires an order trigger")
    builder_attribution = session.builder_attribution
    if request.client_order_id is None:
        request = replace(request, client_order_id=secrets.token_hex(16))
    client_order_id = request.client_order_id
    assert client_order_id is not None

    if take_profit is None and stop_loss is None:
        _, order = await _place_orders_and_wait_for_update(
            session,
            [to_raw_order(request, builder_attribution)],
            client_order_id=client_order_id,
            group=None,
            expires_at=expires_at,
        )
        return PerpsOrderPlacement(order=order)

    rows: list[RawPerpsOrder] = [to_raw_order(request, builder_attribution)]
    exit_buy = request.side == "SELL"
    quantity_string = to_decimal_string("quantity", request.quantity)
    if take_profit is not None:
        rows.append(
            to_raw_tp_sl_order(
                buy=exit_buy,
                instrument_id=request.instrument_id,
                kind="tp",
                quantity=quantity_string,
                builder_attribution=builder_attribution,
                trigger=take_profit,
            )
        )
    if stop_loss is not None:
        rows.append(
            to_raw_tp_sl_order(
                buy=exit_buy,
                instrument_id=request.instrument_id,
                kind="sl",
                quantity=quantity_string,
                builder_attribution=builder_attribution,
                trigger=stop_loss,
            )
        )
    placed, order = await _place_orders_and_wait_for_update(
        session,
        rows,
        client_order_id=client_order_id,
        group="order",
        expires_at=expires_at,
    )
    trigger_index = 1
    take_profit_order = None
    stop_loss_order = None
    if take_profit is not None:
        take_profit_order = PerpsPlacedTpSlOrder(order_id=placed[trigger_index])
        trigger_index += 1
    if stop_loss is not None:
        stop_loss_order = PerpsPlacedTpSlOrder(order_id=placed[trigger_index])
    return PerpsOrderPlacement(
        order=order,
        tp_sl=PerpsPlacedTpSlOrders(
            take_profit=take_profit_order,
            stop_loss=stop_loss_order,
        ),
    )


async def post_orders(
    session: PerpsSession,
    orders: Sequence[PerpsOrderRequest],
    *,
    expires_at: datetime | int | None,
) -> tuple[PerpsPostOrderAck, ...]:
    builder_attribution = session.builder_attribution
    if not orders:
        raise UserInputError("orders must be non-empty")
    acks = await session._send_create_orders(  # pyright: ignore[reportPrivateUsage]
        [to_raw_order(order, builder_attribution) for order in orders],
        batch=True,
        group=None,
        expires_at=expires_at,
    )
    return tuple(acks)


async def place_position_tp_sl(
    session: PerpsSession,
    *,
    instrument_id: int,
    take_profit: PerpsPositionTpSlTrigger | None,
    stop_loss: PerpsPositionTpSlTrigger | PerpsPositionTrailingStop | None,
    expires_at: datetime | int | None,
) -> PerpsPlacedTpSlOrders:
    builder_attribution = session.builder_attribution
    if take_profit is None and stop_loss is None:
        raise UserInputError("Provide take_profit, stop_loss, or both")
    if take_profit is not None and not isinstance(take_profit, PerpsPositionTpSlTrigger):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise UserInputError("take_profit requires a fixed-price position trigger")
    if stop_loss is not None and not isinstance(  # pyright: ignore[reportUnnecessaryIsInstance]
        stop_loss, (PerpsPositionTpSlTrigger, PerpsPositionTrailingStop)
    ):
        raise UserInputError("stop_loss requires a position trigger")
    exit_buy = await _position_exit_buy(session, instrument_id)
    rows: list[RawPerpsOrder] = []
    if take_profit is not None:
        rows.append(
            to_raw_tp_sl_order(
                buy=exit_buy,
                instrument_id=instrument_id,
                kind="tp",
                quantity="0"
                if take_profit.quantity is None
                else to_position_tp_sl_quantity(take_profit.quantity),
                builder_attribution=builder_attribution,
                trigger=take_profit,
            )
        )
    if stop_loss is not None:
        rows.append(
            to_raw_tp_sl_order(
                buy=exit_buy,
                instrument_id=instrument_id,
                kind="sl",
                quantity="0"
                if stop_loss.quantity is None
                else to_position_tp_sl_quantity(stop_loss.quantity),
                builder_attribution=builder_attribution,
                trigger=stop_loss,
            )
        )
    acks = await session._send_create_orders(  # pyright: ignore[reportPrivateUsage]
        rows,
        group="position",
        expires_at=expires_at,
    )
    return protection_result(acks, take_profit is not None, stop_loss is not None)


def protection_result(
    acks: list[PerpsPostOrderAck], take_profit: bool, stop_loss: bool
) -> PerpsPlacedTpSlOrders:
    if len(acks) != int(take_profit) + int(stop_loss):
        raise UnexpectedResponseError("Incomplete position protection receipt")
    if any(ack.status == "unknown" for ack in acks):
        raise PerpsProtectionUnknownError(results=tuple(acks))
    refused = next((ack for ack in acks if ack.status == "err"), None)
    if refused and any(ack.status == "ok" for ack in acks):
        raise PerpsPartialProtectionError(
            refused.error or "Position protection refused", results=tuple(acks)
        )
    placed = [_expect_ok_ack(ack) for ack in acks]
    return PerpsPlacedTpSlOrders(
        take_profit=PerpsPlacedTpSlOrder(order_id=placed[0]) if take_profit else None,
        stop_loss=PerpsPlacedTpSlOrder(order_id=placed[-1]) if stop_loss else None,
    )


async def _place_orders_and_wait_for_update(
    session: PerpsSession,
    rows: list[RawPerpsOrder],
    *,
    client_order_id: str,
    group: PerpsTpSlScope | None,
    expires_at: datetime | int | None,
) -> tuple[list[PerpsOrderId], PerpsOrder]:
    # Buffer matching updates until the receipt identifies the server order ID.
    events: asyncio.Queue[PerpsOrderEvent] = asyncio.Queue(maxsize=128)
    instrument = rows[0][0]

    def observe(event: PerpsSessionEvent) -> bool:
        if (
            isinstance(event, PerpsOrderEvent)
            and event.payload.instrument_id == instrument
            and event.payload.client_order_id == client_order_id
        ):
            if events.full():
                raise UnexpectedResponseError("Too many matching Perps events before receipt")
            events.put_nowait(event)
        return False

    waiter = session._create_event_waiter(observe)  # pyright: ignore[reportPrivateUsage]
    try:
        receipts = await session._send_create_orders(rows, group=group, expires_at=expires_at)  # pyright: ignore[reportPrivateUsage]
        placed = [_expect_ok_ack(ack) for ack in receipts]
        if len(placed) != len(rows):
            raise UnexpectedResponseError("Incomplete Perps order receipt")

        async def confirmed() -> PerpsOrder:
            while True:
                event = await events.get()
                if event.payload.id == placed[0]:
                    return event.payload

        task = asyncio.create_task(confirmed())
        try:
            done, _ = await asyncio.wait(
                [task, waiter.future],
                timeout=_ORDER_PLACEMENT_UPDATE_TIMEOUT_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if task in done:
                return placed, task.result()
            if waiter.future in done:
                waiter.future.result()
            raise SDKTimeoutError("Perps order confirmation timed out")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    finally:
        session._remove_event_waiter(waiter)  # pyright: ignore[reportPrivateUsage]


async def _position_exit_buy(session: PerpsSession, instrument_id: int) -> bool:
    portfolio = await session.fetch_portfolio()
    position = next(
        (item for item in portfolio.positions if item.instrument_id == instrument_id),
        None,
    )
    if position is None or position.size == 0:
        raise UserInputError(f"No open Perps position for instrument {instrument_id}.")
    return position.size < 0


def _expect_ok_ack(ack: PerpsPostOrderAck) -> PerpsOrderId:
    if ack.status == "unknown":
        raise TransportError("Perps outcome unknown. Reconcile before retrying.")
    if ack.status == "err":
        raise RequestRejectedError(ack.error or "Perps command was rejected.", status=200)
    return cast(PerpsOrderId, ack.order_id)


def to_raw_order(
    request: PerpsOrderRequest, builder_attribution: PerpsBuilderAttribution | None = None
) -> RawPerpsOrder:
    expiry_ms = validate_gtd_expiry(request.time_in_force, request.gtd_expiry)
    row: RawPerpsOrder = [
        request.instrument_id,
        request.side == "BUY",
        None if request.price is None else to_decimal_string("price", request.price),
        to_decimal_string("quantity", request.quantity),
        request.time_in_force,
        request.post_only,
        True if request.reduce_only else None,
        request.client_order_id,
        None,
    ]

    if expiry_ms is not None or builder_attribution is not None:
        row.append(expiry_ms)
    if builder_attribution is not None:
        row.append([builder_attribution.address, format(builder_attribution.fee_rate, "f")])
    return row


def to_raw_tp_sl_order(
    *,
    buy: bool,
    instrument_id: int,
    kind: PerpsTpSlKind,
    quantity: str,
    trigger: PerpsTpSlTrigger | PerpsPositionTpSlTrigger | PerpsPositionTrailingStop,
    builder_attribution: PerpsBuilderAttribution | None = None,
) -> RawPerpsOrder:
    trailing = isinstance(trigger, PerpsPositionTrailingStop)
    if trailing and kind != "sl":
        raise UserInputError("Trailing stops are only supported for stop_loss")
    limit_price = getattr(trigger, "limit_price", None)
    if isinstance(trigger, PerpsPositionTrailingStop):
        trigger_row: list[Any] = [
            True,
            None,
            kind,
            trigger.trailing_bps,
            None
            if trigger.activation_price is None
            else format(
                Decimal(to_decimal_string("activation_price", trigger.activation_price)), "f"
            ),
        ]
    else:
        trigger_row = [
            True if limit_price is None else None,
            to_decimal_string("trigger_price", trigger.trigger_price),
            kind,
        ]
    row: RawPerpsOrder = [
        instrument_id,
        buy,
        None if limit_price is None else to_decimal_string("limit_price", limit_price),
        quantity,
        None,
        False,
        True,
        None,
        trigger_row,
    ]

    if builder_attribution is not None:
        row.extend([None, [builder_attribution.address, format(builder_attribution.fee_rate, "f")]])
    return row


def create_orders_op(
    orders: Sequence[RawPerpsOrder], *, group: PerpsTpSlScope | None = None
) -> list[Any]:
    op: list[Any] = ["createOrders", list(orders)]
    if group is not None:
        op.append(group)
    return op


def cancel_orders_op(order_ids: Sequence[int]) -> list[Any]:
    ids: list[int] = []
    for order_id in order_ids:
        if isinstance(order_id, bool) or not isinstance(order_id, int):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise UserInputError("order_ids must contain ints")
        if order_id < 0:
            raise UserInputError("order_ids must be non-negative")
        ids.append(order_id)
    if not ids:
        raise UserInputError("order_ids must be non-empty")
    return ["cancelOrders", ids]


def cancel_orders_by_client_id_op(client_order_ids: Sequence[str]) -> list[Any]:
    ids = [validate_client_order_id(client_order_id) for client_order_id in client_order_ids]
    if not ids:
        raise UserInputError("client_order_ids must be non-empty")
    return ["cancelOrdersCOID", ids]


def cancel_all_orders_op(*, instrument_id: int | None = None) -> list[Any]:
    if instrument_id is None:
        return ["cancelAll", []]
    if isinstance(instrument_id, bool) or not isinstance(instrument_id, int):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise UserInputError("instrument_id must be an int")
    if instrument_id < 0:
        raise UserInputError("instrument_id must be non-negative")
    return ["cancelAll", [instrument_id]]


def auto_cancel_op(*, time_ms: int) -> list[Any]:
    """Build the auto-cancel op: ``time_ms`` arms the switch, ``0`` clears it."""
    if isinstance(time_ms, bool) or not isinstance(time_ms, int):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise UserInputError("time_ms must be an int")
    if time_ms < 0:
        raise UserInputError("time_ms must be non-negative")
    return ["autoCancel", [time_ms]]


def update_leverage_op(*, instrument_id: int, leverage: int, cross_margin: bool) -> list[Any]:
    if isinstance(instrument_id, bool) or not isinstance(instrument_id, int):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise UserInputError("instrument_id must be an int")
    if isinstance(leverage, bool) or not isinstance(leverage, int) or leverage <= 0:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise UserInputError("leverage must be a positive int")
    if not isinstance(cross_margin, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise UserInputError("cross_margin must be a bool")
    return ["updateLeverage", [instrument_id, leverage, cross_margin]]


def update_leverages_op(updates: Sequence[PerpsLeverageUpdate]) -> list[Any]:
    items = list(updates)
    if not 1 <= len(items) <= 100:
        raise UserInputError("updates must contain between 1 and 100 items")

    rows: list[list[int | bool]] = []
    instrument_ids: set[int] = set()
    for update in items:
        if not isinstance(update, PerpsLeverageUpdate):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise UserInputError("updates must contain PerpsLeverageUpdate values")
        if update.instrument_id in instrument_ids:
            raise UserInputError(
                f"updates must contain unique instrument IDs; duplicate {update.instrument_id}"
            )
        instrument_ids.add(update.instrument_id)
        rows.append([update.instrument_id, update.leverage, update.cross_margin])

    return ["updateLeverages", rows]


def update_margin_op(*, instrument_id: int, amount: DecimalInput) -> list[Any]:
    if isinstance(instrument_id, bool) or not isinstance(instrument_id, int):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise UserInputError("instrument_id must be an int")
    if instrument_id < 0:
        raise UserInputError("instrument_id must be non-negative")
    return ["updateMargin", [instrument_id, to_decimal_string("amount", amount)]]


def to_command_body_op(op: Sequence[Any]) -> dict[str, Any]:
    """Convert a signed positional op into the keyed frame body op."""
    op_type = op[0]
    if op_type == "createOrders":
        body: dict[str, Any] = {
            "type": op_type,
            "args": [_to_order_body(row) for row in op[1]],
        }
        if len(op) > 2:
            body["grp"] = op[2]
        return body
    if op_type in ("cancelOrders", "cancelOrdersCOID"):
        return {"type": op_type, "args": op[1]}
    if op_type == "cancelAll":
        args = op[1]
        instrument_id = args[0] if args else None
        return {
            "type": op_type,
            "args": {} if instrument_id is None else {"iid": instrument_id},
        }
    if op_type == "autoCancel":
        (time_ms,) = op[1]
        return {"type": op_type, "args": {"time": time_ms}}
    if op_type == "updateLeverage":
        instrument_id, leverage, cross_margin = op[1]
        return {
            "type": op_type,
            "args": {"cross": cross_margin, "iid": instrument_id, "lev": leverage},
        }
    if op_type == "updateLeverages":
        return {
            "type": op_type,
            "args": [
                {"cross": cross_margin, "iid": instrument_id, "lev": leverage}
                for instrument_id, leverage, cross_margin in op[1]
            ],
        }
    if op_type == "updateMargin":
        instrument_id, amount = op[1]
        return {"type": op_type, "args": {"amt": amount, "iid": instrument_id}}
    raise RuntimeError(f"Unsupported Perps command: {op_type!r}")


def _to_order_body(row: RawPerpsOrder) -> dict[str, Any]:
    body: dict[str, Any] = {"iid": row[0], "buy": row[1], "po": row[5], "qty": row[3]}
    if row[4] is not None:
        body["tif"] = row[4]
    if row[6]:
        body["ro"] = row[6]
    if row[2] is not None:
        body["p"] = row[2]
    if row[7] is not None:
        body["c"] = row[7]
    if row[8] is not None:
        body["tr"] = _to_trigger_body(row[8])
    if len(row) > 9 and row[9] is not None:
        body["gtd_expiry"] = row[9]
    if len(row) > 10 and row[10] is not None:
        body["builder"] = {"address": row[10][0], "fee_rate": row[10][1]}
    return body


def _to_trigger_body(trigger: list[Any]) -> dict[str, Any]:
    body: dict[str, Any] = {"tpsl": trigger[2]}
    if trigger[1] is not None:
        body["trp"] = trigger[1]
    if len(trigger) > 3 and trigger[3] is not None:
        body["trail_bps"] = trigger[3]
    if len(trigger) > 4 and trigger[4] is not None:
        body["act"] = trigger[4]
    if trigger[0] is not None:
        body["market"] = trigger[0]
    return body


__all__ = [
    "RawPerpsOrder",
    "auto_cancel_op",
    "cancel_all_orders_op",
    "cancel_orders_by_client_id_op",
    "cancel_orders_op",
    "create_orders_op",
    "place_order",
    "place_position_tp_sl",
    "post_orders",
    "to_command_body_op",
    "to_raw_order",
    "to_raw_tp_sl_order",
    "update_leverage_op",
    "update_margin_op",
]

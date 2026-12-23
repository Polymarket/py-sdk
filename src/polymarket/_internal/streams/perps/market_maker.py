"""Translate Perps order and strategy commands for a provisioned gateway."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Literal, cast

from eth_account.signers.local import LocalAccount
from pydantic import ConfigDict, Field, TypeAdapter, ValidationError

from polymarket._internal.actions.perps import retail_strategies as strategies
from polymarket._internal.actions.perps.credentials import RetailCredential
from polymarket._internal.actions.perps.signing import now_ms, random_perps_salt
from polymarket._internal.streams.perps.gateway import GatewaySocket
from polymarket._internal.streams.perps.market_frames import InstrumentScale, UInt64
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import (
    RequestRejectedError,
    TransportError,
    UnexpectedResponseError,
    UserInputError,
)
from polymarket.models.base import BaseModel
from polymarket.models.perps._validators import parse_uint64


class _Terminal(BaseModel):
    model_config = ConfigDict(strict=True)
    status: Literal["accepted", "business_rejected", "session_rejected", "rate_limited"]
    order_id: UInt64 | None = None
    reject_label: str | None = None
    outcome_code: int | None = Field(default=None, ge=0, lt=2**32)


class _Member(BaseModel):
    model_config = ConfigDict(strict=True)
    index: int = Field(ge=0)
    error: str | None = None
    terminal: _Terminal | None = None
    client_order_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    status: Literal["accepted", "business_rejected"] | None = None
    outcome_code: int | None = Field(default=None, ge=0, lt=2**32)


_MEMBERS = TypeAdapter(list[_Member])


def _deadline(ms: int | None) -> dict[str, str]:
    if ms is None:
        return {}
    if not 0 < ms <= (2**64 - 1) // 1_000_000:
        raise UserInputError("Invalid gateway command deadline")
    return {"command_deadline_ns": str(ms * 1_000_000)}


def _receipt(frame: dict[str, Any], kind: str, market: int | None = None) -> None:
    if frame["type"] != kind or frame.get("market_id") != market:
        raise UnexpectedResponseError("Inconsistent gateway receipt")
    if market is not None and type(frame["market_id"]) is not int:
        raise UnexpectedResponseError("Invalid gateway market ID")
    try:
        parse_uint64(frame.get("wal_sequence"))
    except ValueError as exc:
        raise UnexpectedResponseError("Invalid gateway receipt sequence") from exc


def _order_fields(order: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "market_id": order["iid"],
        "side": "buy" if order["buy"] else "sell",
        "tif": order["tif"],
        # Cancel-maker self trade prevention, post only, reduce only.
        "flags": 8 | (1 if order["po"] else 0) | (2 if order.get("ro") else 0),
    }
    if "c" in order:
        result["client_order_id"] = order["c"]
    if "gtd_expiry" in order:
        result["expires_at_ns"] = str(order["gtd_expiry"] * 1_000_000)
    if "builder" in order:
        result["builder"] = order["builder"]
    return result


def _leg(order: dict[str, Any], scale: InstrumentScale) -> dict[str, Any]:
    trigger = order["tr"]
    leg: dict[str, Any] = {
        "kind": "take_profit" if trigger["tpsl"] == "tp" else "stop_loss",
        "quantity_lots": strategies.units(order["qty"], scale.quantity_decimals, 2**64 - 1),
    }
    if "trail_bps" in trigger:
        leg["trail_bps"] = trigger["trail_bps"]
    for key, value in (
        ("trigger_price_ticks", trigger.get("trp")),
        ("limit_ticks", order.get("p")),
        ("act", trigger.get("act")),
    ):
        if value is not None:
            leg[key] = strategies.units(value, scale.price_decimals, 2**63 - 1)
    return leg


def _native_order(order: dict[str, Any], scale: InstrumentScale) -> dict[str, Any]:
    if "tr" in order:
        return {
            "type": "place_trigger",
            "scope": "position",
            "market_id": order["iid"],
            "side": "buy" if order["buy"] else "sell",
            "client_trigger_id": "0",
            **_leg(order, scale),
        }
    item = _order_fields(order)
    item["quantity_lots"] = strategies.units(order["qty"], scale.quantity_decimals, 2**64 - 1)
    if "p" in order:
        item["price_ticks"] = strategies.units(order["p"], scale.price_decimals, 2**63 - 1)
    return item


def _order_result(item: dict[str, Any], member: _Member, *, cancel: bool) -> dict[str, Any]:
    coid = item.get("client_order_id", member.client_order_id)
    if member.client_order_id is not None and member.client_order_id != coid:
        raise UnexpectedResponseError("Inconsistent gateway client order ID")
    result: dict[str, Any] = {"coid": coid, "oid": item.get("order_id")}
    if member.error == "outcome_unknown":
        return {**result, "status": "unknown"}
    if member.error:
        return {**result, "status": "err", "error": member.error}
    terminal = member.terminal
    if terminal is None:
        raise UnexpectedResponseError("Missing gateway order result")
    if terminal.status != "accepted":
        reason = terminal.reject_label or (
            str(terminal.outcome_code) if terminal.outcome_code is not None else terminal.status
        )
        return {**result, "status": "err", "error": reason}
    if terminal.order_id is not None and not (cancel and terminal.order_id == 0):
        if result["oid"] is not None and int(result["oid"]) != terminal.order_id:
            raise UnexpectedResponseError("Inconsistent gateway order ID")
        result["oid"] = terminal.order_id
    return {**result, "status": "ok"}


class MarketMakerOrderEntry(GatewaySocket):
    def __init__(
        self,
        url: str,
        key: RetailCredential,
        *,
        signer: LocalAccount | None,
        cancel_on_disconnect: bool,
        on_terminal: Callable[[Exception], None],
        on_disconnect: Callable[[], None],
        api: AsyncTransport,
        account_ready: Callable[[], bool],
    ) -> None:
        super().__init__(
            url,
            key,
            signer=signer,
            cancel_on_disconnect=cancel_on_disconnect,
            on_terminal=on_terminal,
            on_disconnect=on_disconnect,
        )
        self._api = api
        self._account_ready = account_ready

    async def _batch(self, command: dict[str, Any], count: int) -> list[_Member]:
        reply = await self.request(command)
        if reply["type"] != "batch_result":
            raise UnexpectedResponseError("Expected gateway batch receipt")
        try:
            results = _MEMBERS.validate_python(reply.get("results"))
        except ValidationError as error:
            raise UnexpectedResponseError("Invalid gateway batch receipt") from error
        results.sort(key=lambda row: row.index)
        if len(results) != count or any(row.index != i for i, row in enumerate(results)):
            raise UnexpectedResponseError("Inconsistent gateway batch indexes")
        return results

    async def _place(
        self, orders: list[dict[str, Any]], deadline: dict[str, str]
    ) -> list[dict[str, Any]]:
        order, *children = orders
        market = order["iid"]
        command = {"type": "place", **_order_fields(order), "quantity": order["qty"], **deadline}
        if "p" in order:
            command["price"] = order["p"]
        if children:
            scale = await strategies.instrument(self._api, market)
            command["legs"] = [_leg(child, scale) for child in children]
        if not self._account_ready():
            raise TransportError("Perps account feed is unavailable. Order was not sent.")
        reply = await self.request(command)
        _receipt(reply, "order_placed", market)
        if reply.get("order_id") is None:
            raise UnexpectedResponseError(
                "Gateway accepted the order without an order ID. Reconcile before retrying."
            )
        legs = reply.get("leg_ids", [])
        if (
            reply.get("client_order_id") != order["c"]
            or not isinstance(legs, list)
            or len(cast(list[object], legs)) != len(children)
        ):
            raise UnexpectedResponseError("Inconsistent gateway placement receipt")
        return [{"status": "ok", "oid": reply.get("order_id"), "coid": order["c"], "leg_ids": legs}]

    async def _leverage(
        self, updates: list[dict[str, Any]], deadline: dict[str, str], *, single: bool
    ) -> Any:
        results = await self._batch(
            {
                "type": "updateLeverages",
                "args": updates,
                "ts": now_ms(),
                "salt": random_perps_salt(),
                **deadline,
            },
            len(updates),
        )
        receipts: list[dict[str, Any]] = []
        for update, member in zip(updates, results, strict=True):
            iid = update["iid"]
            if member.error == "outcome_unknown":
                if single:
                    raise TransportError("Leverage outcome unknown. Reconcile before retrying.")
                receipts.append({"status": "unknown", "instrument_id": iid})
            elif member.status == "accepted" and member.error is None:
                receipts.append(
                    {
                        "status": "ok",
                        "instrument_id": iid,
                        "leverage": update["lev"],
                        "cross": update["cross"],
                    }
                )
            else:
                if not member.error and member.status is None:
                    raise UnexpectedResponseError("Missing gateway leverage result")
                reason = member.error or str(
                    member.outcome_code if member.outcome_code is not None else member.status
                )
                if single:
                    raise RequestRejectedError(reason, status=200, code=reason)
                receipts.append({"status": "err", "instrument_id": iid, "error": reason})
        return receipts[0] if single else receipts

    async def post(
        self, operation: dict[str, Any], expires_at: int | None, *, batch: bool = False
    ) -> Any:
        kind = operation["type"]
        args = operation["args"]
        deadline = _deadline(expires_at)
        if kind == "cancelAll":
            market = args.get("iid")
            command: dict[str, Any] = {"type": "cancel_all", **deadline}
            if market is not None:
                command["market_id"] = market
            reply = await self.control(command)
            _receipt(reply, "cancel_all_accepted", market)
            if reply.get("failed_count", 0) != 0:
                raise UnexpectedResponseError("Gateway cancel-all was incomplete")
            return {"status": "ok"}
        if kind == "updateMargin":
            reply = await self.control(
                {
                    "type": "update_margin",
                    **args,
                    "ts": now_ms(),
                    "salt": random_perps_salt(),
                    **deadline,
                }
            )
            _receipt(reply, "update_margin_accepted")
            return {"status": "ok"}
        if kind in ("updateLeverage", "updateLeverages"):
            single = kind == "updateLeverage"
            return await self._leverage([args] if single else args, deadline, single=single)
        if kind == "createOrders":
            if not batch and operation.get("grp") != "position":
                return await self._place(args, deadline)
            markets = {order["iid"] for order in args}
            scales = await asyncio.gather(
                *(strategies.instrument(self._api, iid) for iid in markets)
            )
            by_id = {scale.instrument_id: scale for scale in scales}
            items = [_native_order(order, by_id[order["iid"]]) for order in args]
            command_type = "batch_place"
        elif kind in ("cancelOrders", "cancelOrdersCOID"):
            items = [
                {"market_id": row["iid"], "order_id": row["oid"]}
                if "oid" in row
                else {"market_id": row["iid"], "client_order_id": row["coid"]}
                for row in args
            ]
            command_type = "batch_cancel"
        else:
            raise RuntimeError(f"Unexpected Perps operation: {kind}")
        results = await self._batch({"type": command_type, "items": items, **deadline}, len(items))
        return [
            _order_result(item, member, cancel=command_type == "batch_cancel")
            for item, member in zip(items, results, strict=True)
        ]

    async def parent(
        self, api: AsyncTransport, operation: str, data: dict[str, Any], expires_at: int | None
    ) -> dict[str, Any]:
        if operation == "cancel_chase":
            operation = "cancel_parent"
        market = data["iid"] if operation == "place_chase" else data["market_id"]
        reply = await self.control({"type": operation, **data, **_deadline(expires_at)})
        _receipt(reply, "parent_accepted", market)
        if reply.get("operation") != operation:
            raise UnexpectedResponseError("Inconsistent gateway strategy operation")
        try:
            parse_uint64(reply.get("parent_id"))
        except ValueError as exc:
            raise UnexpectedResponseError("Invalid gateway strategy ID") from exc
        return reply

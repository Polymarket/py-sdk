"""Retail strategy receipts and market-unit conversion."""

import secrets
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from polymarket._internal.actions.perps.paging import as_json_dict, to_epoch_ms
from polymarket._internal.actions.perps.trading import protection_result
from polymarket._internal.streams.perps.market_frames import InstrumentScale
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import RequestRejectedError, UnexpectedResponseError, UserInputError
from polymarket.models.perps._validators import parse_uint64
from polymarket.models.perps.orders import PerpsPostOrderAck
from polymarket.models.perps.requests import PerpsPositionTpSlTrigger, PerpsPositionTrailingStop
from polymarket.models.perps.results import PerpsPlacedTpSlOrders
from polymarket.models.perps.twaps import PerpsTwap


def deadline(expires_at: datetime | int | None) -> dict[str, str]:
    ms = to_epoch_ms("expires_at", expires_at)
    return {} if ms is None else {"exp": str(ms)}


def receipt(value: object) -> dict[str, Any]:
    row = as_json_dict(value)
    if row is not None:
        if row.get("ok") is True:
            try:
                parse_uint64(row.get("wal_sequence"))
            except ValueError as exc:
                raise UnexpectedResponseError("Invalid strategy receipt sequence") from exc
            return row
        if row.get("ok") is False and isinstance(row.get("code"), str):
            raise RequestRejectedError(row["code"], status=200, code=row["code"])
    raise UnexpectedResponseError("Invalid Perps strategy receipt")


async def instrument(api: AsyncTransport, market: int) -> InstrumentScale:
    rows = InstrumentScale.parse_response_list(
        await api.get_json("/v1/info/instruments", params={"instrument_id": market})
    )
    for row in rows:
        if row.instrument_id == market:
            return row
    raise UnexpectedResponseError("Perps instrument precision is unavailable")


def units(value: object, decimals: int, maximum: int) -> str:
    d = Decimal(str(value))
    if not d.is_finite() or d < 0 or not 0 <= decimals <= 255:
        raise UserInputError("Invalid Perps price or quantity")
    n, den = d.as_integer_ratio()
    whole, remainder = divmod(n * 10**decimals, den)
    if remainder or whole > maximum:
        raise UserInputError("Value cannot be represented on the Perps instrument grid")
    return str(whole)


async def parent(api: AsyncTransport, kind: str, parent_id: int) -> dict[str, Any]:
    if type(parent_id) is not int or not 0 < parent_id < 2**64:
        raise UserInputError("Invalid Perps strategy ID")
    parents = await api.get_json(
        "/v1/account/parents", params={"kind": kind, "parent_id": str(parent_id)}
    )
    matches = [p for p in parents if p["parent_id"] == str(parent_id)]
    if not matches:
        raise RequestRejectedError("Perps strategy parent was not found", status=404)
    if len(matches) != 1:
        raise UnexpectedResponseError("Expected one matching Perps strategy parent")
    return matches[0]


async def twap_control(
    api: AsyncTransport,
    twap_id: int,
    action: Literal["pause", "resume", "cancel"],
) -> tuple[str, dict[str, Any]]:
    p = await parent(api, "twap", twap_id)
    if action == "cancel":
        operation = "cancel_parent"
        body = {"market_id": p["market"], "parent_id": str(twap_id)}
    else:
        operation = "place_twap"
        body = {
            "market_id": p["market"],
            "target_parent_id": str(twap_id),
            "side": p["side"],
            "client_order_id": secrets.token_hex(16),
            "action": 2 if action == "pause" else 3,
        }
    return operation, body


async def active_twaps(api: AsyncTransport) -> tuple[PerpsTwap, ...]:
    rows = await api.get_json("/v1/account/parents", params={"kind": "twap"})
    result: list[PerpsTwap] = []
    markets: dict[int, InstrumentScale] = {}
    for p in rows:
        if p["status"] != "open":
            continue
        iid = p["market"]
        if iid not in markets:
            markets[iid] = await instrument(api, iid)
        m = markets[iid]
        terms, progress = p["execution"], p["twap"]
        if terms is None or progress is None:
            raise UnexpectedResponseError("Missing active TWAP terms")
        start, duration = int(progress["start_at_ns"]), int(progress["duration_ns"])
        coid = p.get("client_order_id")
        result.append(
            PerpsTwap.parse_response(
                {
                    "twid": p["parent_id"],
                    "iid": iid,
                    "buy": p["side"] == "buy",
                    "qty": f"{p['total']}e-{m.quantity_decimals}",
                    "fill": f"{p['filled']}e-{m.quantity_decimals}",
                    "dur": duration // 1_000_000,
                    "ivl": int(terms["twap"]["interval_ns"]) // 1_000_000,
                    "rnd": progress["randomized"],
                    "ro": terms["reduce_only"],
                    "slip_bps": terms["slip_bps"],
                    "min_px": f"{progress['min_price_ticks']}e-{m.price_decimals}",
                    "max_px": f"{progress['max_price_ticks']}e-{m.price_decimals}",
                    "st": "paused" if progress["paused"] else "running",
                    "slices": progress["slices_sent"],
                    "slice_count": progress["slice_count"],
                    "sts": start // 1_000_000,
                    "ets": (start + duration) // 1_000_000,
                    "cts": int(p["created_at_ns"]) // 1_000_000
                    if p.get("created_at_ns") is not None
                    else None,
                    "coid": progress.get("source_client_order_id")
                    or (bytes(coid).hex() if coid is not None else None),
                    "oid": progress.get("bound_child_id"),
                }
            )
        )
    return tuple(result)


async def trailing_protection(
    api: AsyncTransport,
    market: int,
    buy: bool,
    tp: PerpsPositionTpSlTrigger | None,
    sl: PerpsPositionTrailingStop,
    expires_at: datetime | int | None,
) -> PerpsPlacedTpSlOrders:
    m = await instrument(api, market)
    items: list[dict[str, Any]] = []
    for kind, leg in (("take_profit", tp), ("stop_loss", sl)):
        if leg is None:
            continue
        item: dict[str, Any] = {
            "type": "place_trigger",
            "client_trigger_id": "0",
            "market_id": market,
            "scope": "position",
            "side": "buy" if buy else "sell",
            "kind": kind,
            "quantity_lots": units(leg.quantity or "0", m.quantity_decimals, 2**64 - 1),
        }
        if isinstance(leg, PerpsPositionTrailingStop):
            item["trail_bps"] = leg.trailing_bps
            if leg.activation_price is not None:
                item["act"] = units(leg.activation_price, m.price_decimals, 2**63 - 1)
        else:
            item["trigger_price_ticks"] = units(leg.trigger_price, m.price_decimals, 2**63 - 1)
        items.append(item)
    body: dict[str, Any] = {"request_id": secrets.randbits(32), "items": items}
    ms = to_epoch_ms("expires_at", expires_at)
    if ms is not None:
        body["command_deadline_ns"] = str(ms * 1_000_000)
    reply = await api.post_json("/v1/orders/batch", json=body)
    batch = as_json_dict(reply)
    if batch is None or not isinstance(batch.get("results"), list):
        raise UnexpectedResponseError("Invalid Perps protection batch receipt")
    rows = batch["results"]
    if len(rows) != len(items):
        raise UnexpectedResponseError("Incomplete position protection receipt")
    acks: list[PerpsPostOrderAck] = []
    for index, raw in enumerate(rows):
        r = as_json_dict(raw)
        if r is None or type(r.get("index")) is not int or r["index"] != index:
            raise UnexpectedResponseError("Position protection receipts are out of order")
        outcome = as_json_dict(r.get("terminal")) or r
        if r.get("error") == "outcome_unknown":
            ack = {"status": "unknown"}
        elif r.get("error") or outcome.get("status") != "accepted":
            ack = {
                "status": "err",
                "error": r.get("error") or outcome.get("reject_label") or "Protection refused",
            }
        else:
            ack = {"status": "ok", "oid": outcome.get("order_id")}
        acks.append(PerpsPostOrderAck.parse_response(ack))
    return protection_result(acks, tp is not None, True)

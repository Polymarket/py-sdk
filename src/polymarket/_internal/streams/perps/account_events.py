"""Map retail account publications to the session iterator."""

from collections.abc import Iterator
from typing import Any

from pydantic import TypeAdapter

from polymarket.models.perps.events import PerpsResyncEvent, PerpsSessionEvent

_EVENTS: TypeAdapter[PerpsSessionEvent] = TypeAdapter(PerpsSessionEvent)
_LEG_STATES = {
    "waiting_parent": "untriggered",
    "armed": "armed",
    "child_pending": "activated",
    "child_resting": "activated",
    "consumed": "activated",
    "cancelled": "cancelled",
    "expired": "expired",
}


def account_events(frame: dict[str, Any]) -> Iterator[PerpsSessionEvent]:
    if frame["type"] == "notification":
        facts = frame["facts"]
        if facts.get("ch") != "notifications":
            return
        meta = {
            "channel": "notifications",
            "timestamp": facts["ts"],
            "sequence": facts["sq"],
            "event_timestamp": facts["ets"] or None,
        }
        if facts.get("type") == "resync":
            yield PerpsResyncEvent.model_validate({**meta, "reason": "server"})
        else:
            yield _EVENTS.validate_python(
                {**meta, "type": "notification", "payload": facts["data"]}
            )
        return

    timestamp = frame["timestamp"]

    def event(kind: str, channel: str, payload: object) -> PerpsSessionEvent:
        return _EVENTS.validate_python(
            {
                "type": kind,
                "channel": channel,
                "payload": payload,
                "timestamp": timestamp,
                "event_timestamp": timestamp or None,
                "sequence": frame["seq"],
            }
        )

    if frame["type"] == "builder_fills":
        yield event("builder_fill", "builderFills", frame["fills"])
        return
    changes: list[dict[str, Any]] = []
    if frame.get("delivery") == "snapshot":
        changes.extend({"family": "order", "facts": r} for r in frame["orders"])
        changes.extend({"family": "balance", "facts": r} for r in frame["balances"])
        changes.extend(
            {"family": "protection", "facts": r} for r in frame.get("protection_legs", [])
        )
        if frame.get("portfolio") is not None:
            changes.append({"family": "portfolio", "facts": frame["portfolio"]})
    changes.extend(frame.get("changes", []))
    for change in changes:
        family = change["family"]
        f = change.get("facts", change)
        if family == "order":
            yield event("order", "orders", f)
        elif family == "fill":
            yield event("fill", "fills", [{**f, "instrument_id": f["market"]}])
        elif family == "protection":
            yield event(
                "tpsl", f"tpsl::{f['market']}", {"oid": f["leg_id"], "st": _LEG_STATES[f["state"]]}
            )
        elif family == "portfolio":
            if f.get("fee_tier") is None or any(
                p.get(key) is None
                for p in f["positions"]
                for key in ("accumulated_funding", "leverage", "symbol")
            ):
                yield PerpsResyncEvent(reason="sequence_gap", channel="portfolio")
                continue
            positions = [
                {**p, "instrument_id": p["market"], "cumulative_funding": p["accumulated_funding"]}
                for p in f["positions"]
            ]
            margin = {
                key: f[key]
                for key in (
                    "available_order_margin",
                    "total_initial_margin",
                    "total_maintenance_margin",
                    "total_position_value",
                )
            }
            yield event(
                "portfolio",
                "portfolio",
                {
                    **f,
                    "timestamp": timestamp,
                    "positions": positions,
                    "margin": {**margin, "total_account_value": f["equity"]},
                },
            )
        elif family == "balance":
            if any(f.get(key) is None for key in ("symbol", "balance", "value")):
                yield PerpsResyncEvent(reason="sequence_gap", channel="balances")
            else:
                yield event("balance", "balances", {**f, "asset": f["symbol"]})
        elif family == "deposit":
            if f.get("amount") is None and f["status"] == "confirmed":
                yield PerpsResyncEvent(reason="sequence_gap", channel="deposits")
            else:
                yield event(
                    "deposit",
                    "deposits",
                    {
                        **f,
                        "asset": (f.get("asset") if f.get("amount") is not None else None)
                        or f["token"],
                        "amount": f["amount"] if f.get("amount") is not None else f["amount_atoms"],
                    },
                )
        elif family == "withdrawal":
            if f.get("amount") is None or f.get("fee") is None:
                yield PerpsResyncEvent(reason="sequence_gap", channel="withdrawals")
            else:
                yield event(
                    "withdrawal", "withdrawals", {**f, "asset": f.get("asset") or f["token"]}
                )
        elif family == "funding":
            yield event(
                "funding",
                "funding",
                {
                    "id": f["receipt_id"],
                    "instrument_id": f["market_id"],
                    "size": f["position_size"],
                    "funding_rate": f["effective_funding_rate"],
                    "funding_asset": f["funding_asset"],
                    "funding": f["funding_payment"],
                    "timestamp": int(f["timestamp_ns"]) // 1000000,
                },
            )

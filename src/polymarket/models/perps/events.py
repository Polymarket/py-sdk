"""Perps realtime event models."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, field_validator

from polymarket.models.base import BaseModel
from polymarket.models.perps._validators import (
    _parse_epoch_ms,  # pyright: ignore[reportPrivateUsage]
    _parse_event_horizon,  # pyright: ignore[reportPrivateUsage]
)
from polymarket.models.perps.account import PerpsBalance, PerpsFundingPayment, PerpsPortfolio
from polymarket.models.perps.builder_events import PerpsBuilderFillEvent
from polymarket.models.perps.funds import PerpsDepositUpdate, PerpsWithdrawalUpdate
from polymarket.models.perps.market import (
    PerpsBbo,
    PerpsBookUpdate,
    PerpsCandleBatch,
    PerpsStatistic,
    PerpsTickerUpdate,
    PerpsTrade,
)
from polymarket.models.perps.notifications import PerpsNotification
from polymarket.models.perps.orders import PerpsFill, PerpsOrder
from polymarket.models.perps.types import PerpsOrderId, PerpsTpSlLifecycleStatus


class _PerpsEventEnvelope(BaseModel):
    event_timestamp: datetime | None
    """Newest reflected event time; None means the event horizon is unknown."""

    @field_validator("event_timestamp", mode="before")
    @classmethod
    def _validate_event_timestamp(cls, value: object) -> object:
        return None if value is None else _parse_event_horizon(value)

    @field_validator("timestamp", mode="before", check_fields=False)
    @classmethod
    def _validate_timestamp(cls, value: object) -> object:
        return _parse_epoch_ms(value)


class PerpsTradeEvent(_PerpsEventEnvelope):
    """Public trades printed in one update for a subscribed instrument."""

    topic: Literal["perps.trades"] = "perps.trades"
    type: Literal["trade"]
    channel: str
    timestamp: datetime | None
    sequence: int
    omitted: int
    payload: list[PerpsTrade]


class PerpsBboEvent(_PerpsEventEnvelope):
    """A best bid/ask update for a subscribed instrument."""

    topic: Literal["perps.bbo"] = "perps.bbo"
    type: Literal["bbo"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsBbo


class PerpsBookEvent(_PerpsEventEnvelope):
    """An 20-level order book snapshot for a subscribed instrument."""

    topic: Literal["perps.book"] = "perps.book"
    type: Literal["book"]
    channel: str
    timestamp: datetime | None
    sequence: int
    payload: PerpsBookUpdate


class PerpsTickerEvent(_PerpsEventEnvelope):
    """A ticker update for a subscribed instrument."""

    topic: Literal["perps.tickers"] = "perps.tickers"
    type: Literal["ticker"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsTickerUpdate


class PerpsStatisticEvent(_PerpsEventEnvelope):
    """A trading statistics update for a subscribed instrument."""

    topic: Literal["perps.statistics"] = "perps.statistics"
    type: Literal["statistic"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsStatistic


class PerpsCandleEvent(_PerpsEventEnvelope):
    """A candle batch for a subscribed instrument and interval."""

    topic: Literal["perps.candles"] = "perps.candles"
    type: Literal["candle"]
    channel: str
    timestamp: datetime
    status: Literal["pending", "ready"]
    sequence: int
    payload: PerpsCandleBatch


PerpsMarketEvent = Annotated[
    PerpsTradeEvent
    | PerpsBboEvent
    | PerpsBookEvent
    | PerpsTickerEvent
    | PerpsStatisticEvent
    | PerpsCandleEvent,
    Field(discriminator="type"),
]


class PerpsBalanceEvent(_PerpsEventEnvelope):
    """A balance update for the session account."""

    type: Literal["balance"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsBalance


class PerpsPortfolioEvent(_PerpsEventEnvelope):
    """A portfolio snapshot update for the session account."""

    type: Literal["portfolio"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsPortfolio


class PerpsOrderEvent(_PerpsEventEnvelope):
    """An order lifecycle update for the session account."""

    type: Literal["order"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsOrder


class PerpsFillEvent(_PerpsEventEnvelope):
    """Fill updates in one frame for the session account."""

    type: Literal["fill"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: list[PerpsFill]


class PerpsFundingEvent(_PerpsEventEnvelope):
    """A funding payment update for the session account."""

    type: Literal["funding"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsFundingPayment


class PerpsDepositEvent(_PerpsEventEnvelope):
    """A deposit status update for the session account."""

    type: Literal["deposit"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsDepositUpdate


class PerpsWithdrawalEvent(_PerpsEventEnvelope):
    """A withdrawal status update for the session account."""

    type: Literal["withdrawal"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsWithdrawalUpdate


class PerpsTpSlUpdate(BaseModel):
    """Lifecycle state of one take-profit/stop-loss trigger order."""

    order_id: PerpsOrderId = Field(validation_alias="oid")
    status: PerpsTpSlLifecycleStatus = Field(validation_alias="st")
    reason: str | None = None


class PerpsTpSlEvent(_PerpsEventEnvelope):
    """A take-profit/stop-loss lifecycle update for the session account."""

    type: Literal["tpsl"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsTpSlUpdate


class PerpsNotificationEvent(_PerpsEventEnvelope):
    """An account notification for the session account."""

    type: Literal["notification"]
    channel: str
    timestamp: datetime
    sequence: int
    payload: PerpsNotification


class PerpsResyncEvent(BaseModel):
    """A signal that session state should be refetched.

    Emitted after a reconnect, when a gap is detected in a channel's
    sequence numbers, and when the server reports dropped ``notifications``
    frames (``reason="server"``); a server resync's ``sequence`` is the
    highest engine sequence among the dropped notifications.
    """

    type: Literal["resync"] = "resync"
    reason: Literal["reconnect", "sequence_gap", "server"]
    channel: str | None = None
    previous_sequence: int | None = None
    sequence: int | None = None
    timestamp: datetime | None = None
    event_timestamp: datetime | None = None
    """Server-attested event horizon; None for unknown horizons and local recovery."""

    @field_validator("event_timestamp", mode="before")
    @classmethod
    def _validate_event_timestamp(cls, value: object) -> object:
        return None if value is None else _parse_event_horizon(value)

    @field_validator("timestamp", mode="before")
    @classmethod
    def _validate_timestamp(cls, value: object) -> object:
        return _parse_epoch_ms(value)


PerpsSessionEvent = (
    PerpsBalanceEvent
    | PerpsBuilderFillEvent
    | PerpsPortfolioEvent
    | PerpsOrderEvent
    | PerpsFillEvent
    | PerpsFundingEvent
    | PerpsDepositEvent
    | PerpsWithdrawalEvent
    | PerpsNotificationEvent
    | PerpsTpSlEvent
    | PerpsResyncEvent
)

_SessionUpdateEvent = Annotated[
    PerpsBalanceEvent
    | PerpsBuilderFillEvent
    | PerpsPortfolioEvent
    | PerpsOrderEvent
    | PerpsFillEvent
    | PerpsFundingEvent
    | PerpsDepositEvent
    | PerpsWithdrawalEvent
    | PerpsNotificationEvent
    | PerpsTpSlEvent,
    Field(discriminator="type"),
]

__all__ = [
    "PerpsBalanceEvent",
    "PerpsBboEvent",
    "PerpsBookEvent",
    "PerpsCandleEvent",
    "PerpsDepositEvent",
    "PerpsFillEvent",
    "PerpsFundingEvent",
    "PerpsMarketEvent",
    "PerpsNotificationEvent",
    "PerpsOrderEvent",
    "PerpsPortfolioEvent",
    "PerpsResyncEvent",
    "PerpsSessionEvent",
    "PerpsStatisticEvent",
    "PerpsTickerEvent",
    "PerpsTpSlEvent",
    "PerpsTpSlUpdate",
    "PerpsTradeEvent",
    "PerpsWithdrawalEvent",
]

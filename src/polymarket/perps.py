"""Experimental Perps trading session types.

Experimental: This API may change in a breaking way in any release, including
patch releases.

Open a session with :meth:`polymarket.AsyncSecureClient.open_perps_session`.
"""

from dataclasses import replace
from urllib.parse import urlsplit

from polymarket._internal.environment import create_environment, get_environment_config
from polymarket._internal.perps_session import PerpsSession
from polymarket.environments import PRODUCTION, Environment
from polymarket.errors import UserInputError
from polymarket.models.perps.notifications import (
    PerpsNotificationEntry,
    PerpsNotificationsPage,
    PerpsNotificationsPaginator,
)
from polymarket.models.perps.orders import (
    PerpsBatchLeverageResult,
    PerpsCancelOrderErrorCode,
    PerpsCancelOrderRejection,
    PerpsCancelOrderResult,
    PerpsCancelOrderSuccess,
    PerpsCancelOrderUnknown,
    PerpsLeverageUpdateRejection,
    PerpsLeverageUpdateUnknown,
)
from polymarket.models.perps.requests import (
    PerpsCancelRetryOptions,
    PerpsClientOrderTarget,
    PerpsLeverageUpdate,
    PerpsOrderTarget,
)
from polymarket.models.perps.results import (
    PerpsOrderPlacement,
    PerpsPlacedTpSlOrder,
    PerpsPlacedTpSlOrders,
)


def perps_environment(
    *,
    rest_url: str,
    account_ws_url: str,
    order_ws_url: str,
    provisioned: bool = False,
    base: Environment = PRODUCTION,
) -> Environment:
    """Configure the Perps endpoints for an async client.

    Set provisioned=True only for a provisioned market-maker order gateway.
    The account feed and other client services use their usual protocols.
    """
    if type(provisioned) is not bool:
        raise UserInputError("provisioned must be a bool")
    for url, scheme in ((rest_url, "https"), (account_ws_url, "wss"), (order_ws_url, "wss")):
        parsed = urlsplit(url)
        if parsed.scheme != scheme or not parsed.hostname:
            raise UserInputError(f"Expected a secure {scheme}:// Perps URL")
    return create_environment(
        name=f"{base.name}-perps",
        config=replace(
            get_environment_config(base),
            perps_url=rest_url,
            perps_account_ws_url=account_ws_url,
            perps_order_ws_url=order_ws_url,
            perps_provisioned=provisioned,
        ),
    )


__all__ = [
    "perps_environment",
    "PerpsNotificationEntry",
    "PerpsBatchLeverageResult",
    "PerpsLeverageUpdate",
    "PerpsLeverageUpdateRejection",
    "PerpsLeverageUpdateUnknown",
    "PerpsNotificationsPage",
    "PerpsNotificationsPaginator",
    "PerpsCancelOrderErrorCode",
    "PerpsCancelOrderRejection",
    "PerpsCancelOrderUnknown",
    "PerpsCancelOrderResult",
    "PerpsCancelOrderSuccess",
    "PerpsOrderTarget",
    "PerpsClientOrderTarget",
    "PerpsCancelRetryOptions",
    "PerpsOrderPlacement",
    "PerpsPlacedTpSlOrder",
    "PerpsPlacedTpSlOrders",
    "PerpsSession",
]

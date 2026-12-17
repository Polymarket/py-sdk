"""Client creation, renewal and logout against controlled authentication responses."""

# pyright: reportPrivateUsage=false
import asyncio
import time
from typing import Any

import httpx
import pytest
import respx
from _bearer import fake_access_token
from eth_account import Account

from polymarket import (
    AsyncSecureClient,
    BearerCredentials,
    PlatformApiKey,
    SecureClient,
)
from polymarket._internal.environment import PRODUCTION_CONFIG
from polymarket.errors import RequestRejectedError, UnexpectedResponseError, UserInputError

PRIVATE_KEY = "0x" + "44" * 32
SIGNER = Account.from_key(PRIVATE_KEY).address
OTHER_WALLET = "0x00000000000000000000000000000000000000aa"
AUTH = PRODUCTION_CONFIG.predictions_url


def _token(*, wallet: str | None = SIGNER, lifetime: int = 900) -> str:
    return fake_access_token(
        sub=SIGNER, wallet=wallet, clob_api_key="trading-key", exp=int(time.time()) + lifetime
    )


def _issued(
    access_token: str, refresh_token: str = "refresh", wallet: str = SIGNER
) -> dict[str, Any]:
    return {
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "expiresIn": 900,
        "refreshExpiresIn": 604800,
        "identity": {
            "signer": SIGNER,
            "wallet": wallet,
            "signatureType": 0,
            "clobApiKey": "trading-key",
        },
    }


def _challenge() -> dict[str, Any]:
    return {
        "challengeId": "2f1c8a1e-6f3b-4c1e-9d2a-3b4c5d6e7f80",
        "expiresAt": "2026-11-10T12:00:00Z",
        "typedData": {
            "domain": {"name": "ClobAuthDomain", "version": "1", "chainId": 137},
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                ],
                "ClobAuth": [
                    {"name": "address", "type": "address"},
                    {"name": "timestamp", "type": "string"},
                    {"name": "nonce", "type": "uint256"},
                    {"name": "message", "type": "string"},
                ],
            },
            "primaryType": "ClobAuth",
            "message": {
                "address": SIGNER,
                "timestamp": "1700000000",
                "nonce": "0",
                "message": "This message attests that I control the given wallet",
            },
        },
    }


def _route(
    router: respx.MockRouter, method: str, url: str, *responses: httpx.Response
) -> list[httpx.Request]:
    """Serve ``responses`` in order, repeating the last, and record each request."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responses[min(len(requests), len(responses)) - 1]

    router.route(method=method, url=url).mock(side_effect=respond)
    return requests


def _ok(payload: object) -> httpx.Response:
    return httpx.Response(200, json=payload)


def test_saved_session_for_another_wallet_is_rejected_after_lookup() -> None:
    saved = BearerCredentials(access_token=_token(), refresh_token="saved-refresh")
    with respx.mock(assert_all_called=True) as router:
        lookup = _route(router, "GET", f"{AUTH}/v1/auth/session", _ok(_issued(saved.access_token)))
        with pytest.raises(UserInputError, match="bound to wallet"):
            SecureClient.create(private_key=PRIVATE_KEY, wallet=OTHER_WALLET, credentials=saved)
    assert len(lookup) == 1


def test_failed_creation_ends_the_new_session_without_reporting_it() -> None:
    issued_elsewhere = _token(wallet=OTHER_WALLET)
    changes: list[BearerCredentials] = []
    with respx.mock(assert_all_called=True) as router:
        _route(router, "POST", f"{AUTH}/v1/auth/challenge", _ok(_challenge()))
        _route(
            router,
            "POST",
            f"{AUTH}/v1/auth/login",
            _ok(_issued(issued_elsewhere, wallet=OTHER_WALLET)),
        )
        logout = _route(router, "POST", f"{AUTH}/v1/auth/logout", httpx.Response(204))

        with pytest.raises(UnexpectedResponseError, match="does not match"):
            SecureClient.create(
                private_key=PRIVATE_KEY, wallet=SIGNER, on_credentials_changed=changes.append
            )

    assert logout[0].headers["Authorization"] == f"Bearer {issued_elsewhere}"
    assert changes == []


def test_expired_access_token_is_renewed_and_the_request_replayed_once() -> None:
    saved = BearerCredentials(access_token=_token(), refresh_token="refresh")
    renewed = _token()
    expired = httpx.Response(401, json={"error": "expired", "code": "expired_access_token"})
    with respx.mock(assert_all_called=True) as router:
        _route(router, "POST", f"{AUTH}/v1/auth/refresh", _ok(_issued(renewed)))
        status = _route(
            router,
            "GET",
            f"{AUTH}/v1/me/trading-status",
            expired,
            _ok({"closed_only": False}),
        )

        with SecureClient._create(
            private_key=PRIVATE_KEY, credentials=saved, validate_credentials=False
        ) as client:
            assert client.get_closed_only_mode() is False

    headers = [request.headers["Authorization"] for request in status]
    assert headers == [f"Bearer {saved.access_token}", f"Bearer {renewed}"]


def test_a_second_expired_token_rejection_is_not_replayed() -> None:
    saved = BearerCredentials(access_token=_token(), refresh_token="refresh")
    expired = httpx.Response(401, json={"error": "expired", "code": "expired_access_token"})
    with respx.mock(assert_all_called=True) as router:
        _route(router, "POST", f"{AUTH}/v1/auth/refresh", _ok(_issued(_token())))
        status = _route(router, "GET", f"{AUTH}/v1/me/trading-status", expired)

        with (
            SecureClient._create(
                private_key=PRIVATE_KEY, credentials=saved, validate_credentials=False
            ) as client,
            pytest.raises(RequestRejectedError) as error,
        ):
            client.get_closed_only_mode()

    assert error.value.code == "expired_access_token"
    assert len(status) == 2


@pytest.mark.parametrize("async_client", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("expired", [False, True], ids=["valid", "expired"])
def test_restore_uses_server_identity_and_only_renews_expired_credentials(
    async_client: bool, expired: bool
) -> None:
    saved = BearerCredentials(access_token="saved-access", refresh_token="saved-refresh")
    renewed = BearerCredentials(access_token="new-access", refresh_token="new-refresh")
    changes: list[BearerCredentials] = []
    key = PlatformApiKey("test-platform-key")
    metadata = {
        "identity": {"signer": SIGNER, "wallet": OTHER_WALLET, "signatureType": 2},
        "expiresIn": 600,
    }
    with respx.mock(assert_all_called=True) as router:
        responses = [httpx.Response(401, json={"code": "expired_access_token"})] if expired else []
        lookup = _route(router, "GET", f"{AUTH}/v1/auth/session", *responses, _ok(metadata))
        refresh: list[httpx.Request] = []
        if expired:
            refresh = _route(
                router,
                "POST",
                f"{AUTH}/v1/auth/refresh",
                _ok({**_issued(renewed.access_token, renewed.refresh_token), **metadata}),
            )
        router.get(path="/v1/wallets/deployed").mock(return_value=_ok({"deployed": True}))
        if async_client:

            async def run() -> None:
                async with await AsyncSecureClient.create(
                    private_key=PRIVATE_KEY,
                    credentials=saved,
                    platform_api_key=key,
                    on_credentials_changed=changes.append,
                ) as client:
                    assert client.wallet.lower() == OTHER_WALLET.lower()
                    assert client.wallet_type == "GNOSIS_SAFE"
                    assert client.credentials == (renewed if expired else saved)

            asyncio.run(run())
        else:
            with SecureClient.create(
                private_key=PRIVATE_KEY,
                credentials=saved,
                platform_api_key=key,
                on_credentials_changed=changes.append,
            ) as client:
                assert client.wallet.lower() == OTHER_WALLET.lower()
                assert client.wallet_type == "GNOSIS_SAFE"
                assert client.credentials == (renewed if expired else saved)
    assert changes == ([renewed] if expired else [])
    assert [r.headers["Authorization"] for r in lookup] == ["Bearer saved-access"] + (
        ["Bearer new-access"] if expired else []
    )
    assert all("X-API-Key" not in request.headers for request in [*lookup, *refresh])


@pytest.mark.parametrize("async_client", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("failed_call", ["session", "wallet"])
def test_restore_reports_the_renewed_pair_before_a_followup_request_fails(
    async_client: bool, failed_call: str
) -> None:
    saved = BearerCredentials(access_token="saved-access", refresh_token="saved-refresh")
    renewed = BearerCredentials(access_token="new-access", refresh_token="new-refresh")
    identity = {"signer": SIGNER, "wallet": OTHER_WALLET, "signatureType": 2}
    unavailable = httpx.Response(503, json={"code": "service_unavailable"})
    notifications: list[tuple[BearerCredentials, int]] = []

    with respx.mock(assert_all_called=True) as router:
        lookup = _route(
            router,
            "GET",
            AUTH + "/v1/auth/session",
            httpx.Response(401, json={"code": "expired_access_token"}),
            unavailable
            if failed_call == "session"
            else _ok({"identity": identity, "expiresIn": 900}),
        )
        _route(
            router,
            "POST",
            AUTH + "/v1/auth/refresh",
            _ok({**_issued(renewed.access_token, renewed.refresh_token), "identity": identity}),
        )
        if failed_call == "wallet":
            router.get(path="/v1/wallets/deployed").mock(return_value=unavailable)

        def save(credentials: BearerCredentials) -> None:
            notifications.append((credentials, len(lookup)))

        with pytest.raises(RequestRejectedError) as rejected:
            if async_client:
                asyncio.run(
                    AsyncSecureClient.create(
                        private_key=PRIVATE_KEY, credentials=saved, on_credentials_changed=save
                    )
                )
            else:
                SecureClient.create(
                    private_key=PRIVATE_KEY, credentials=saved, on_credentials_changed=save
                )

    assert rejected.value.code == "service_unavailable"
    assert len(lookup) == 2
    assert notifications == [(renewed, 1)]


@pytest.mark.parametrize("async_client", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    "identity",
    [
        {"signer": OTHER_WALLET, "wallet": SIGNER, "signatureType": 0},
        {"signer": SIGNER, "wallet": OTHER_WALLET, "signatureType": 2},
        {"signer": SIGNER},
    ],
    ids=["wrong-signer", "wrong-wallet", "walletless"],
)
def test_restore_rejects_an_unusable_refreshed_identity_before_notifying(
    async_client: bool, identity: dict[str, object]
) -> None:
    saved = BearerCredentials(access_token="saved-access", refresh_token="saved-refresh")
    changes: list[BearerCredentials] = []
    with respx.mock(assert_all_called=True) as router:
        lookup = _route(
            router,
            "GET",
            AUTH + "/v1/auth/session",
            httpx.Response(401, json={"code": "expired_access_token"}),
        )
        _route(
            router,
            "POST",
            AUTH + "/v1/auth/refresh",
            _ok({**_issued("renewed-access"), "identity": identity}),
        )
        with pytest.raises(UserInputError):
            if async_client:
                asyncio.run(
                    AsyncSecureClient.create(
                        private_key=PRIVATE_KEY,
                        wallet=SIGNER,
                        credentials=saved,
                        on_credentials_changed=changes.append,
                    )
                )
            else:
                SecureClient.create(
                    private_key=PRIVATE_KEY,
                    wallet=SIGNER,
                    credentials=saved,
                    on_credentials_changed=changes.append,
                )
    assert len(lookup) == 1
    assert changes == []


@pytest.mark.parametrize("async_client", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (401, "invalid_refresh_token", "expired_access_token"),
        (503, "service_unavailable", "service_unavailable"),
    ],
)
def test_restore_exposes_the_initiating_rejection_or_refresh_outage(
    async_client: bool, status: int, code: str, expected: str
) -> None:
    saved = BearerCredentials(access_token="saved-access", refresh_token="saved-refresh")
    with respx.mock(assert_all_called=True) as router:
        lookup = _route(
            router,
            "GET",
            f"{AUTH}/v1/auth/session",
            httpx.Response(401, json={"code": "expired_access_token"}),
        )
        refresh = _route(
            router, "POST", f"{AUTH}/v1/auth/refresh", httpx.Response(status, json={"code": code})
        )
        with pytest.raises(RequestRejectedError) as raised:
            if async_client:
                asyncio.run(AsyncSecureClient.create(private_key=PRIVATE_KEY, credentials=saved))
            else:
                SecureClient.create(private_key=PRIVATE_KEY, credentials=saved)
        assert raised.value.code == expected
        assert len(lookup) == len(refresh) == 1


@pytest.mark.parametrize(
    "identity",
    [{"signer": SIGNER}, {"signer": OTHER_WALLET, "wallet": OTHER_WALLET, "signatureType": 0}],
)
def test_restore_rejects_a_session_without_a_wallet_or_for_another_signer(
    identity: dict[str, object],
) -> None:
    with respx.mock(assert_all_called=True) as router:
        _route(
            router, "GET", f"{AUTH}/v1/auth/session", _ok({"identity": identity, "expiresIn": 900})
        )
        with pytest.raises(UserInputError):
            SecureClient.create(
                private_key=PRIVATE_KEY,
                credentials=BearerCredentials(access_token="opaque", refresh_token="refresh"),
            )


@pytest.mark.parametrize("operation", ["read", "logout"])
@pytest.mark.parametrize("async_client", [False, True], ids=["sync", "async"])
def test_expired_request_preserves_its_error_when_refresh_is_rejected(
    operation: str, async_client: bool
) -> None:
    saved = BearerCredentials(access_token="saved-access", refresh_token="saved-refresh")
    method, path = (
        ("GET", "/v1/me/trading-status") if operation == "read" else ("POST", "/v1/auth/logout")
    )
    with respx.mock(assert_all_called=True) as router:
        _route(router, "GET", f"{AUTH}/v1/auth/session", _ok(_issued(saved.access_token)))
        calls = _route(
            router, method, AUTH + path, httpx.Response(401, json={"code": "expired_access_token"})
        )
        refresh = _route(
            router,
            "POST",
            f"{AUTH}/v1/auth/refresh",
            httpx.Response(401, json={"code": "invalid_refresh_token"}),
        )
        with pytest.raises(RequestRejectedError) as rejection:
            if async_client:

                async def run() -> None:
                    async with await AsyncSecureClient.create(
                        private_key=PRIVATE_KEY, credentials=saved
                    ) as client:
                        if operation == "read":
                            await client.get_closed_only_mode()
                        else:
                            await client.end_authentication()

                asyncio.run(run())
            else:
                with SecureClient.create(private_key=PRIVATE_KEY, credentials=saved) as client:
                    if operation == "read":
                        client.get_closed_only_mode()
                    else:
                        client.end_authentication()
    assert rejection.value.code == "expired_access_token"
    assert len(calls) == len(refresh) == 1


def test_invalid_access_token_on_lookup_is_returned_directly() -> None:
    with respx.mock(assert_all_called=True) as router:
        _route(
            router,
            "GET",
            f"{AUTH}/v1/auth/session",
            httpx.Response(401, json={"code": "invalid_access_token"}),
        )
        with pytest.raises(RequestRejectedError) as rejection:
            SecureClient.create(
                private_key=PRIVATE_KEY,
                credentials=BearerCredentials(
                    access_token="saved-access", refresh_token="saved-refresh"
                ),
            )
    assert rejection.value.code == "invalid_access_token"

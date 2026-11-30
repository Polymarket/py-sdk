"""Platform API Key placement across controlled responses."""

# pyright: reportDeprecated=false

# pyright: reportPrivateUsage=false
import asyncio
from typing import Any

import pytest
import respx
from eth_account import Account

from polymarket import (
    AsyncSecureClient,
    BuilderApiKey,
    PlatformApiKey,
    PublicClient,
    RelayerApiKey,
    RequestRejectedError,
    SecureClient,
    UserInputError,
)
from polymarket._internal.environment import PRODUCTION_CONFIG
from polymarket._internal.prediction_signing import validate_api_key_combination

PRIVATE_KEY = "0x" + "55" * 32
SIGNER = Account.from_key(PRIVATE_KEY).address
API = PRODUCTION_CONFIG.predictions_url
KEY = PlatformApiKey("pk_test_attribution")


def test_platform_key_cannot_be_combined_with_a_builder_key() -> None:
    builder = BuilderApiKey(key="k", secret="c2VjcmV0", passphrase="p")

    with respx.mock(assert_all_called=False) as router:
        with pytest.raises(UserInputError, match="not both"):
            SecureClient.create(private_key=PRIVATE_KEY, api_key=builder, platform_api_key=KEY)
        with pytest.raises(UserInputError, match="not both"):
            asyncio.run(
                AsyncSecureClient.create(
                    private_key=PRIVATE_KEY, api_key=builder, platform_api_key=KEY
                )
            )

    assert router.calls.call_count == 0


def test_platform_key_with_a_relayer_key_is_accepted() -> None:
    validate_api_key_combination(
        RelayerApiKey(key="k", address=SIGNER),  # pyright: ignore[reportDeprecated]
        KEY,
    )


def test_rejections_that_echo_the_key_are_redacted() -> None:
    with respx.mock(assert_all_called=True) as router:
        router.get(f"{API}/v1/markets").respond(
            403, json={"error": f"key {KEY.key} is not allowed", "code": "forbidden"}
        )
        with (
            PublicClient(platform_api_key=KEY) as client,
            pytest.raises(RequestRejectedError) as error,
        ):
            client.list_markets().first_page()

    assert KEY.key not in str(error.value)
    assert error.value.code == "forbidden"


def test_challenge_rejections_do_not_echo_the_key_in_the_code() -> None:
    with respx.mock(assert_all_called=True) as router:
        router.post(f"{API}/v1/auth/challenge").respond(401, json={"code": KEY.key})
        with (
            PublicClient(platform_api_key=KEY) as client,
            pytest.raises(RequestRejectedError) as error,
        ):
            client.create_ownership_challenge(signer_address=SIGNER)

    assert error.value.code is None
    assert KEY.key not in str(error.value)


@pytest.mark.parametrize(
    ("request_input", "message"),
    [
        ({"signer_address": None}, "signer_address"),
        ({"signer_address": "not-an-address"}, "signer_address"),
        ({"signer_address": SIGNER, "wallet": 42}, "wallet"),
        ({"signer_address": SIGNER, "nonce": -1}, "nonce"),
    ],
)
def test_untrusted_challenge_input_is_rejected_before_any_request(
    request_input: dict[str, Any], message: str
) -> None:
    with (
        respx.mock(assert_all_called=False) as router,
        PublicClient(platform_api_key=KEY) as client,
        pytest.raises(UserInputError, match=message),
    ):
        client.create_ownership_challenge(**request_input)

    assert not router.calls

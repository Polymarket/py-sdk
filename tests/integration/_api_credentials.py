"""API credentials that migration tests exchange for a session.

Side effect: creates or derives the signer's API credentials at a dedicated
nonce. They are never revoked.
"""

import time

import httpx
from eth_account.signers.local import LocalAccount

from polymarket import ApiKeyCreds, Environment
from polymarket._internal.environment import get_environment_config

# API credentials the migration tests set up for themselves, apart from other keys of the signer.
MIGRATION_NONCE = 3


def obtain_api_credentials(environment: Environment, signer: LocalAccount) -> ApiKeyCreds:
    """Obtain API credentials for ``signer`` directly from the trading service.

    The SDK no longer manages these credentials, so migration tests set them up themselves.
    """
    config = get_environment_config(environment)
    timestamp = str(int(time.time()))
    signature = signer.sign_typed_data(
        full_message={
            "domain": {"name": "ClobAuthDomain", "version": "1", "chainId": config.chain_id},
            "primaryType": "ClobAuth",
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
            "message": {
                "address": signer.address,
                "timestamp": timestamp,
                "nonce": MIGRATION_NONCE,
                "message": "This message attests that I control the given wallet",
            },
        }
    ).signature
    headers = {
        "POLY_ADDRESS": signer.address,
        "POLY_SIGNATURE": "0x" + signature.hex(),
        "POLY_TIMESTAMP": timestamp,
        "POLY_NONCE": str(MIGRATION_NONCE),
    }
    with httpx.Client(base_url=config.clob_url, timeout=30) as http:
        response = http.post("/auth/api-key", headers=headers)
        if not response.is_success:
            response = http.get("/auth/derive-api-key", headers=headers)
    assert response.is_success
    body = response.json()
    return ApiKeyCreds(key=body["apiKey"], secret=body["secret"], passphrase=body["passphrase"])

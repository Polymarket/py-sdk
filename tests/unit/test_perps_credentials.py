"""Retail proof interop using the account_query fixture from sdks/read-key/vectors.json."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from blake3 import blake3
from eth_account import Account
from eth_keys import keys

from polymarket._internal.actions.perps.credentials import (
    RetailCredential,
    open_credential,
    revoke_credentials,
)
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import UserInputError

_VECTOR: dict[str, Any] = {
    "fields": {
        "accountId": 7,
        "delegationDigest": "b38bd8e9f10e43c7b927a891a5d313054f2c9a3921787e7e4efac4fe4fe62ed2",
        "delegationNonce": "18446744073709551614",
        "ed25519Seed": "4242424242424242424242424242424242424242424242424242424242424242",
        "expiresAtUnixMs": "4000000000000",
        "scope": 8,
        "sessionPublicKey": "2152f8d19b791d24453242e15f2eab6cb7cffa7b6a5ed30097960e069881db12",
        "walletSignature": "436ddff760a7599c6c5b25804b895cda6139e8d3e62be0df960920f75810b4566e16c4ff3ae2c56ce11a9dd094c41012d4d3761071629611d025c32f45499db800",
    },
    "query": "cursor=a%2Fb%2Bc%3D&limit=25&label=caf%C3%A9+fund",
    "timestamp": "1800000000123",
    "nonce": "17375808098319191535",
    "header": "Matchbox-Session 7:2152f8d19b791d24453242e15f2eab6cb7cffa7b6a5ed30097960e069881db12:4000000000000:18446744073709551614:8:436ddff760a7599c6c5b25804b895cda6139e8d3e62be0df960920f75810b4566e16c4ff3ae2c56ce11a9dd094c41012d4d3761071629611d025c32f45499db800:1800000000123:17375808098319191535:9e3d6d69297272b534d70914c856a3fbdf4a169b732f6cf162ffcda41055888d441e7dd503f0deb16762f2c42e7819f9610867a18fecd0f7a8f47755be7c4c0c",
    "path": "/v1/account/fills",
}

_DOMAIN = {
    "name": "Polymarket Matchbox",
    "version": "1",
    "chainId": 137,
    "salt": "0x" + "00" * 24 + "fedcba9876543210",
}


def test_protocol_vector_and_saved_credential_round_trip() -> None:
    f = _VECTOR["fields"]
    signature = bytes.fromhex(f["walletSignature"])
    digest = bytes.fromhex(f["delegationDigest"])
    owner = keys.Signature(signature).recover_public_key_from_msg_hash(digest).to_checksum_address()
    saved = {
        "account_id": int(f["accountId"]),
        "private_key": "0x" + f["ed25519Seed"],
        "expires_at": datetime.fromtimestamp(int(f["expiresAtUnixMs"]) / 1000, tz=UTC),
        "nonce": f["delegationNonce"],
        "scope": int(f["scope"]),
        "wallet_signature": "0x" + f["walletSignature"],
    }
    key = RetailCredential(saved, _DOMAIN, owner)
    assert key.digest == digest
    assert (
        key.authorization(
            "GET",
            _VECTOR["path"],
            blake3(b"MBX-READ-V1" + _VECTOR["query"].encode()).digest(),
            timestamp=int(_VECTOR["timestamp"]),
            nonce=int(_VECTOR["nonce"]),
        )
        == _VECTOR["header"]
    )
    encoded = json.loads(key.credentials.model_dump_json())
    assert RetailCredential(encoded, _DOMAIN, owner).credentials == key.credentials
    assert isinstance(encoded["nonce"], str)
    for display in (repr(key.credentials), str(key.credentials), key.credentials._repr_html_()):
        assert saved["private_key"] not in display and saved["wallet_signature"] not in display
    for name, value in (
        ("nonce", 2**64),
        ("nonce", True),
        ("nonce", 1.0),
        ("nonce", "01"),
        ("scope", False),
        ("account_id", 0),
        ("expires_at", "2000-01-01T12:00:00Z"),
    ):
        with pytest.raises(UserInputError):
            RetailCredential({**saved, name: value}, _DOMAIN, owner)
    with pytest.raises(UserInputError):
        RetailCredential(saved, {**_DOMAIN, "chainId": 1}, owner)


def test_v1_fallback_resume_and_self_revocation() -> None:
    owner = Account.create()
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        paths.append(path)
        if path == "/v1/info/auth":
            return httpx.Response(200, json={**_DOMAIN, "chainId": "137"})
        if path == "/v1/accounts/resolve":
            assert request.url.params["wallet_signature"].startswith("0x")
            return httpx.Response(200, json={"address": owner.address, "account_id": 3})
        assert path == "/v1/account/credentials/delete"
        assert request.headers["authorization"].startswith("Matchbox-Session 3:")
        return httpx.Response(200, json={"ok": True, "wal_sequence": "1"})

    async def run() -> None:
        async with httpx.AsyncClient(
            base_url="https://perps.test", transport=httpx.MockTransport(handler)
        ) as client:
            api = AsyncTransport(base_url="https://perps.test", client=client)
            key = await open_credential(
                api, owner, {"proxy": "v1", "secret": "v1"}, timedelta(hours=1)
            )
            saved = key.credentials.model_dump(mode="json")
            assert (await open_credential(api, owner, saved, None)).digest == key.digest
            await revoke_credentials(api, owner=owner.address, credentials=saved)
            with pytest.raises(UserInputError):
                await open_credential(api, owner, {"wallet_signature": "bad"}, None)

    asyncio.run(run())
    assert paths.count("/v1/accounts/resolve") == 1

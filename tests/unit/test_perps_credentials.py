# pyright: reportPrivateUsage=false
"""Retail proof interop using the account_query fixture from sdks/read-key/vectors.json."""

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from blake3 import blake3
from eth_account import Account
from eth_keys.datatypes import Signature
from perps_retail_fixture import DOMAIN, VECTOR, vector_key

from polymarket._internal.actions.perps.credentials import (
    RetailCredential,
    open_credential,
    revoke_credentials,
)
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import UserInputError


def test_protocol_vector_and_saved_credential_round_trip() -> None:
    key = vector_key()
    digest = bytes.fromhex(VECTOR["fields"]["delegationDigest"])
    saved = key.credentials.model_dump()
    owner = (
        Signature(bytes.fromhex(VECTOR["fields"]["walletSignature"]))
        .recover_public_key_from_msg_hash(digest)
        .to_checksum_address()
    )
    assert key.digest == digest
    assert (
        key.authorization(
            "GET",
            VECTOR["path"],
            blake3(b"MBX-READ-V1" + VECTOR["query"].encode()).digest(),
            timestamp=int(VECTOR["timestamp"]),
            nonce=int(VECTOR["nonce"]),
        )
        == VECTOR["header"]
    )
    encoded = json.loads(key.credentials.model_dump_json())
    assert RetailCredential(encoded, DOMAIN, owner).credentials == key.credentials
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
            RetailCredential({**saved, name: value}, DOMAIN, owner)
    with pytest.raises(UserInputError):
        RetailCredential(saved, {**DOMAIN, "chainId": 1}, owner)


def test_v1_fallback_resume_and_self_revocation() -> None:
    owner = Account.create()
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        paths.append(path)
        if path == "/v1/info/auth":
            return httpx.Response(200, json={**DOMAIN, "chainId": "137"})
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

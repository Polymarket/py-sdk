"""Public protocol test vector and local account socket for retail session tests."""

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from eth_keys.datatypes import Signature
from websockets import Subprotocol
from websockets.asyncio.server import ServerConnection, serve

from polymarket._internal.actions.perps.credentials import RetailCredential

VECTOR: dict[str, Any] = {
    "fields": {
        "accountId": 7,
        "delegationDigest": "b38bd8e9f10e43c7b927a891a5d313054f2c9a3921787e7e4efac4fe4fe62ed2",
        "delegationNonce": "18446744073709551614",
        "ed25519Seed": "4242424242424242424242424242424242424242424242424242424242424242",
        "expiresAtUnixMs": "4000000000000",
        "scope": 8,
        "sessionPublicKey": "2152f8d19b791d24453242e15f2eab6cb7cffa7b6a5ed30097960e069881db12",
        "walletSignature": (
            "436ddff760a7599c6c5b25804b895cda6139e8d3e62be0df960920f75810b4566e16c4ff3ae"
            "2c56ce11a9dd094c41012d4d3761071629611d025c32f45499db800"
        ),
    },
    "query": "cursor=a%2Fb%2Bc%3D&limit=25&label=caf%C3%A9+fund",
    "timestamp": "1800000000123",
    "nonce": "17375808098319191535",
    "header": (
        "Matchbox-Session 7:2152f8d19b791d24453242e15f2eab6cb7cffa7b6a5ed30097960e06"
        "9881db12:4000000000000:18446744073709551614:8:436ddff760a7599c6c5b25804b895"
        "cda6139e8d3e62be0df960920f75810b4566e16c4ff3ae2c56ce11a9dd094c41012d4d37610"
        "71629611d025c32f45499db800:1800000000123:17375808098319191535:9e3d6d6929727"
        "2b534d70914c856a3fbdf4a169b732f6cf162ffcda41055888d441e7dd503f0deb16762f2c4"
        "2e7819f9610867a18fecd0f7a8f47755be7c4c0c"
    ),
    "path": "/v1/account/fills",
}

DOMAIN = {
    "name": "Polymarket Matchbox",
    "version": "1",
    "chainId": 137,
    "salt": "0x" + "00" * 24 + "fedcba9876543210",
}


def vector_key() -> RetailCredential:
    f = VECTOR["fields"]
    signature = bytes.fromhex(f["walletSignature"])
    digest = bytes.fromhex(f["delegationDigest"])
    owner = Signature(signature).recover_public_key_from_msg_hash(digest).to_checksum_address()
    saved = {
        "account_id": int(f["accountId"]),
        "private_key": "0x" + f["ed25519Seed"],
        "expires_at": datetime.fromtimestamp(int(f["expiresAtUnixMs"]) / 1000, tz=UTC),
        "nonce": f["delegationNonce"],
        "scope": int(f["scope"]),
        "wallet_signature": "0x" + f["walletSignature"],
    }
    return RetailCredential(saved, DOMAIN, owner)


@dataclass
class AccountServer:
    url: str = ""
    connection: ServerConnection | None = None
    generation: int = 0

    async def send(self, frame: dict[str, Any]) -> None:
        assert self.connection is not None
        await self.connection.send(
            json.dumps(
                {
                    "schema": 0,
                    "subscription_id": "account::7",
                    "account": 7,
                    "generation_id": str(self.generation),
                    "wal_identity": str(vector_key().wal_identity),
                    **frame,
                }
            )
        )

    async def changes(self, *changes: dict[str, Any], seq: int = 2) -> None:
        await self.send(
            {
                "type": "order_lifecycle",
                "delivery": "changes",
                "seq": str(seq),
                "timestamp": 1767225600000,
                "changes": list(changes),
            }
        )

    async def serve(self, ws: ServerConnection) -> None:
        self.generation += 1
        self.connection = ws
        wal = str(vector_key().wal_identity)
        await ws.send(
            json.dumps(
                {
                    "schema": 0,
                    "type": "challenge",
                    "plane": "0000000000000001",
                    "wal_identity": wal,
                    "nonce": "ab" * 32,
                }
            )
        )
        sub = json.loads(await ws.recv())
        assert sub["op"] == "subscribe" and sub["channel"] == "account"
        assert sub["authorization"].startswith("Matchbox-Session 7:")
        await self.send(
            {
                "type": "subscribed",
                "request_id": sub["request_id"],
                "delivery": "snapshot",
                "cut": {"wal_identity": wal, "seq": "1"},
                "include": sub.get("include", []),
            }
        )
        await ws.wait_closed()


@asynccontextmanager
async def account_server() -> AsyncGenerator[AccountServer, None]:
    account = AccountServer()
    async with serve(
        account.serve, "127.0.0.1", 0, subprotocols=[Subprotocol("matchbox-push-v0-account")]
    ) as server:
        account.url = f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}"
        yield account

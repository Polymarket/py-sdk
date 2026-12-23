"""Wallet authorization and Ed25519 proofs for the retail account."""

from __future__ import annotations

import json
import re
import secrets
import struct
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
from blake3 import blake3
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_account.signers.local import LocalAccount
from eth_keys.exceptions import BadSignature
from eth_utils.crypto import keccak
from pydantic import ValidationError

from polymarket._internal.actions.perps.paging import as_json_dict
from polymarket._internal.actions.perps.signing import now_ms, sign_owner_typed_data
from polymarket.clients._transport import AsyncTransport
from polymarket.errors import UnexpectedResponseError, UserInputError
from polymarket.models.perps.credentials import PerpsCredentials, PerpsMarketMakerGrant

DEFAULT_CREDENTIAL_TTL = timedelta(days=7)
_FORWARDING_SCOPE = (1 << 30) | 1 | 2
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_DELEGATION_FIELDS = [
    {"name": "accountId", "type": "uint32"},
    {"name": "sessionPublicKey", "type": "bytes32"},
    {"name": "expiresAtUnixMs", "type": "uint64"},
    {"name": "nonce", "type": "uint64"},
    {"name": "scope", "type": "uint32"},
]


async def signing_domain(api: AsyncTransport) -> dict[str, Any]:
    domain = as_json_dict(await api.get_json("/v1/info/auth"))
    if not (
        domain is not None
        and domain.get("name") == "Polymarket Matchbox"
        and domain.get("version") == "1"
        and isinstance(domain.get("chainId"), str)
        and re.fullmatch(r"[1-9][0-9]{0,15}", domain["chainId"])
        and isinstance(domain.get("salt"), str)
        and re.fullmatch(r"0x0{48}[0-9a-fA-F]{16}", domain["salt"])
        and int(domain["salt"], 16) != 0
    ):
        raise UnexpectedResponseError("Invalid Perps signing domain")
    return {
        "name": domain["name"],
        "version": "1",
        "chainId": int(domain["chainId"]),
        "salt": domain["salt"],
    }


def _typed(
    domain: dict[str, Any], name: str, fields: list[dict[str, str]], message: dict[str, Any]
) -> dict[str, Any]:
    return {"domain": domain, "primaryType": name, "types": {name: fields}, "message": message}


def _consent(
    domain: dict[str, Any], account: int, public: bytes, expiry: int, nonce: int, scope: int
) -> dict[str, Any]:
    return _typed(
        domain,
        "MatchboxSessionDelegation",
        _DELEGATION_FIELDS,
        {
            "accountId": account,
            "sessionPublicKey": public,
            "expiresAtUnixMs": expiry,
            "nonce": nonce,
            "scope": scope,
        },
    )


class RetailCredential:
    def __init__(self, saved: object, domain: dict[str, Any], owner: str) -> None:
        try:
            data = PerpsCredentials.model_validate(saved)
        except ValidationError:
            raise UserInputError("Invalid saved Perps credential") from None
        self.expiry = (data.expires_at - _EPOCH) // timedelta(milliseconds=1)
        if self.expiry <= now_ms():
            raise UserInputError("Perps credentials have expired")
        self.credentials = data
        self.wal_identity = int(domain["salt"], 16)
        self._key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(data.private_key[2:]))
        self.public = self._key.public_key().public_bytes_raw()
        self._domain = domain
        self._owner = owner
        self.digest = self._verified_digest(self.public, data.scope, data)
        self._forwarding_digest: bytes | None = None
        if data.market_maker_grant is not None:
            grant = data.market_maker_grant
            self._forwarding_digest = self._verified_digest(
                bytes.fromhex(grant.gateway_public_key[2:]), _FORWARDING_SCOPE, grant
            )

    def _verified_digest(
        self, public: bytes, scope: int, grant: PerpsCredentials | PerpsMarketMakerGrant
    ) -> bytes:
        message = encode_typed_data(
            full_message=_consent(
                self._domain, self.credentials.account_id, public, self.expiry, grant.nonce, scope
            )
        )
        try:
            recovered = Account.recover_message(message, signature=grant.wallet_signature)
        except (ValueError, TypeError, ArithmeticError, BadSignature):
            raise UserInputError("Invalid Perps delegation signature") from None
        if recovered.lower() != self._owner.lower():
            raise UserInputError("Perps credentials do not match this wallet and deployment")
        return keccak(b"\x19" + message.version + message.header + message.body)

    def market_maker_hello(
        self,
        challenge: str,
        keys: list[str] | None,
        cancel_on_disconnect: bool,
        signer: LocalAccount | None,
    ) -> dict[str, Any]:
        data = self.credentials
        if now_ms() >= self.expiry:
            raise UserInputError("Perps credentials have expired")
        if data.scope & 3 != 3:
            raise UserInputError("Gateway trading requires order entry and open order access")
        if keys and self.public.hex() in keys:
            raise UserInputError("The gateway must use a different key from the caller")
        grant = data.market_maker_grant
        if grant is None:
            if not keys or signer is None:
                raise UserInputError("Missing market-maker gateway authorization")
            public = bytes.fromhex(keys[0])
            nonce = secrets.randbits(64)
            consent = _consent(
                self._domain, data.account_id, public, self.expiry, nonce, _FORWARDING_SCOPE
            )
            grant = PerpsMarketMakerGrant(
                gateway_public_key="0x" + keys[0],
                nonce=nonce,
                wallet_signature=sign_owner_typed_data(
                    signer, consent, what="Perps forwarding grant"
                ),
            )
            self._forwarding_digest = self._verified_digest(public, _FORWARDING_SCOPE, grant)
            self.credentials = data.model_copy(update={"market_maker_grant": grant})
        gateway = grant.gateway_public_key[2:].lower()
        if gateway == self.public.hex() or (keys is not None and gateway not in keys):
            raise UserInputError("The saved market-maker grant does not match this gateway")
        assert self._forwarding_digest is not None
        payload = (
            b"matchbox/ws-mm/hello/v1\x00"
            + bytes.fromhex(challenge)
            + struct.pack("<I?", data.account_id, cancel_on_disconnect)
            + self.digest
            + self._forwarding_digest
        )

        def delegation(
            key: str, scope: int, proof: PerpsCredentials | PerpsMarketMakerGrant
        ) -> dict[str, Any]:
            return {
                "account_id": data.account_id,
                "session_public_key": key,
                "expires_at_unix_ms": self.expiry,
                "nonce": proof.nonce,
                "scope": scope,
                "wallet_signature": proof.wallet_signature[2:].lower(),
            }

        return {
            "type": "hello",
            "version": 1,
            "account_id": data.account_id,
            "caller_delegation": delegation(self.public.hex(), data.scope, data),
            "delegation": delegation(gateway, _FORWARDING_SCOPE, grant),
            "features": {"cancel_on_disconnect": cancel_on_disconnect},
            "signature": self._key.sign(payload).hex(),
        }

    def authorization(
        self,
        method: str,
        path: str,
        content_hash: bytes,
        *,
        timestamp: int | None = None,
        nonce: int | None = None,
    ) -> str:
        ts = now_ms() if timestamp is None else timestamp
        if ts >= self.expiry:
            raise UserInputError("Perps credentials have expired")
        request_nonce = secrets.randbits(64) if nonce is None else nonce
        m, p = method.encode(), path.encode()
        c = self.credentials
        payload = b"".join(
            [
                b"MBX-RETAIL-V1",
                self.digest,
                struct.pack("<IH", c.account_id, len(m)),
                m,
                struct.pack("<H", len(p)),
                p,
                content_hash,
                struct.pack("<QQ", ts, request_nonce),
            ]
        )
        return "Matchbox-Session " + ":".join(
            map(
                str,
                (
                    c.account_id,
                    self.public.hex(),
                    self.expiry,
                    c.nonce,
                    c.scope,
                    c.wallet_signature[2:].lower(),
                    ts,
                    request_nonce,
                    self._key.sign(payload).hex(),
                ),
            )
        )

    def write_proof(self, method: str, path: str, body: bytes) -> str:
        return self.authorization(method, path, blake3(body).digest())

    def account_proof(self, plane: str, wal: str, nonce: str) -> str:
        if int(wal) != self.wal_identity:
            raise UnexpectedResponseError("Account feed belongs to another deployment")
        raw = b"MBX-PLANE-V1" + struct.pack("<QQ", int(plane, 16), int(wal)) + bytes.fromhex(nonce)
        return self.authorization("SUBSCRIBE", "/account", blake3(raw).digest())

    async def sign_request(self, request: httpx.Request) -> None:
        path = request.url.path
        if request.method == "GET" or (
            request.method == "POST" and path == "/v1/info/position-snapshots"
        ):
            data = request.url.query if request.method == "GET" else request.content
            proof = self.authorization(request.method, path, blake3(b"MBX-READ-V1" + data).digest())
        else:
            proof = self.write_proof(request.method, path, request.content)
        request.headers["Authorization"] = proof


async def open_credential(
    api: AsyncTransport, signer: LocalAccount, saved: object, expires_in: timedelta | None
) -> RetailCredential:
    domain = await signing_domain(api)
    if isinstance(saved, PerpsCredentials) or (
        isinstance(saved, Mapping)
        and ("wallet_signature" in saved or ("account_id" in saved and "private_key" in saved))
    ):
        return RetailCredential(cast(object, saved), domain, signer.address)
    ttl = DEFAULT_CREDENTIAL_TTL if expires_in is None else expires_in
    if ttl < timedelta(milliseconds=1):
        raise UserInputError("expires_in must be at least one millisecond")
    resolution = sign_owner_typed_data(
        signer, _typed(domain, "MatchboxAccountResolution", [], {}), what="Perps account resolution"
    )
    row = as_json_dict(
        await api.get_json("/v1/accounts/resolve", params={"wallet_signature": resolution})
    )
    if (
        row is None
        or not isinstance(row.get("address"), str)
        or (
            row["address"].lower().removeprefix("0x") != signer.address.lower().removeprefix("0x")
            or type(row.get("account_id")) is not int
            or not 0 < row["account_id"] < 2**32
        )
    ):
        raise UnexpectedResponseError("No resolved Perps account for this signer")
    expiry = now_ms() + ttl // timedelta(milliseconds=1)
    key = Ed25519PrivateKey.generate()
    nonce = secrets.randbits(64)
    scope = 1 | 2 | 8 | 64
    consent = _consent(
        domain, row["account_id"], key.public_key().public_bytes_raw(), expiry, nonce, scope
    )
    data = PerpsCredentials(
        account_id=row["account_id"],
        private_key="0x" + key.private_bytes_raw().hex(),
        expires_at=_EPOCH + timedelta(milliseconds=expiry),
        nonce=nonce,
        scope=scope,
        wallet_signature=sign_owner_typed_data(signer, consent, what="Perps delegation"),
    )
    return RetailCredential(data, domain, signer.address)


async def revoke_credentials(api: AsyncTransport, *, owner: str, credentials: object) -> None:
    credential = RetailCredential(credentials, await signing_domain(api), owner)
    path = "/v1/account/credentials/delete"
    body = {"digest": credential.digest.hex()}
    proof = credential.write_proof("POST", path, json.dumps(body, separators=(",", ":")).encode())
    reply = as_json_dict(await api.post_json(path, json=body, headers={"Authorization": proof}))
    if reply is None or reply.get("ok") is not True:
        raise UnexpectedResponseError("Perps credential revocation was not confirmed")

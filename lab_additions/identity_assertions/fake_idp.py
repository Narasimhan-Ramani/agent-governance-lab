"""A fake identity provider that signs short-lived role assertions.

Lab only: HMAC with a shared secret stands in for a real IdP's signature.
It shows WHERE identity is checked, not how Entra or any real IdP behaves.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

ROLES = {"proposer", "approver", "resolver"}


class AssertionError_(Exception):
    """Raised when an assertion cannot be trusted. Message is the reason."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class VerifiedPrincipal:
    principal: str
    role: str
    assertion_id: str
    expires_at: datetime


class FakeIdentityProvider:
    def __init__(self, secret: bytes | None = None, issuer: str = "fake-idp"):
        self._secret = secret or secrets.token_bytes(32)
        self.issuer = issuer

    def issue(self, principal: str, role: str, ttl: timedelta = timedelta(minutes=5),
              now: datetime | None = None) -> str:
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        if not principal:
            raise ValueError("principal is required")
        now = now or datetime.now(timezone.utc)
        claims = {
            "iss": self.issuer,
            "sub": principal,
            "role": role,
            "exp": (now + ttl).isoformat(),
            "jti": secrets.token_hex(8),
        }
        body = _b64(json.dumps(claims, sort_keys=True).encode())
        sig = _b64(hmac.new(self._secret, body.encode(), hashlib.sha256).digest())
        return f"{body}.{sig}"

    def verify(self, token: object, required_role: str,
               now: datetime | None = None) -> VerifiedPrincipal:
        if not isinstance(token, str) or token.count(".") != 1:
            raise AssertionError_("not a signed assertion")
        body, sig = token.split(".")
        expected = _b64(hmac.new(self._secret, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            raise AssertionError_("signature does not verify")
        try:
            claims = json.loads(_unb64(body))
        except Exception as exc:  # malformed body with a valid sig is impossible, but be strict
            raise AssertionError_("unreadable assertion") from exc
        if claims.get("iss") != self.issuer:
            raise AssertionError_("wrong issuer")
        now = now or datetime.now(timezone.utc)
        expires_at = datetime.fromisoformat(claims["exp"])
        if now >= expires_at:
            raise AssertionError_("assertion expired")
        if claims.get("role") != required_role:
            raise AssertionError_(
                f"assertion is for role {claims.get('role')!r}, not {required_role!r}")
        return VerifiedPrincipal(claims["sub"], claims["role"], claims["jti"], expires_at)

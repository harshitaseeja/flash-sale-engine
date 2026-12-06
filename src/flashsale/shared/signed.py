"""Compact signed tokens: `base64url(json payload) "." base64url(HMAC-SHA256)`.

Used for merchant buyer tokens (ADR-0013), queue tickets and admission tokens (ADR-0014). One
fixed algorithm, so there's no `alg` header to confuse; signatures are compared in constant time;
`exp` (unix seconds) is mandatory and always checked. Standard library only.
"""

import base64
import hashlib
import hmac
import json
from typing import Any


class InvalidToken(ValueError):
    """Malformed, wrongly signed, or expired. Callers never learn which (no oracle)."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(payload: dict[str, Any], secret: bytes) -> str:
    if "exp" not in payload:
        raise ValueError("signed tokens must expire")
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    mac = hmac.new(secret, body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64(mac)}"


def verify(token: str, secret: bytes, now_s: float) -> dict[str, Any]:
    try:
        body, mac = token.split(".")
        expected = hmac.new(secret, body.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(mac)):
            raise InvalidToken
        payload: dict[str, Any] = json.loads(_unb64(body))
    except (ValueError, json.JSONDecodeError) as e:
        raise InvalidToken from e
    if not isinstance(payload.get("exp"), int | float) or payload["exp"] <= now_s:
        raise InvalidToken
    return payload

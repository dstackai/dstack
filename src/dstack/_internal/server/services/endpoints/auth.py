"""Endpoint auth epoch helpers (JWT material keyed by auth_epoch)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Optional
from uuid import UUID

from dstack._internal.server import settings


def mint_endpoint_token(
    endpoint_id: UUID,
    auth_epoch: int,
    *,
    secret: Optional[str] = None,
) -> str:
    """Issue an opaque bearer token bound to (endpoint_id, auth_epoch)."""
    material = (
        secret
        or getattr(settings, "DSTACK_ENDPOINT_AUTH_SECRET", None)
        or "dstack-endpoint-dev"
    )
    nonce = secrets.token_hex(8)
    msg = f"{endpoint_id.hex}:{auth_epoch}:{nonce}".encode()
    sig = hmac.new(material.encode(), msg, hashlib.sha256).hexdigest()[:24]
    return f"ep.{endpoint_id.hex}.{auth_epoch}.{nonce}.{sig}"


def revoke_epoch(auth_epoch: int) -> int:
    """Bump auth epoch so previously minted tokens become invalid."""
    return auth_epoch + 1

"""Canonical 32-byte remote secrets; callers own authentication and scope."""

import base64
import hashlib
import secrets


def validate_secret(value: str) -> str:
    """Require 32 bytes encoded as 43 canonical unpadded base64url ASCII chars."""
    if not isinstance(value, str) or len(value) != 43:
        raise ValueError("Remote secret has an invalid format.")
    try:
        raw = base64.b64decode(value + "=", altchars=b"-_", validate=True)
    except (ValueError, UnicodeError):
        raise ValueError("Remote secret has an invalid format.") from None
    if len(raw) != 32 or base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != value:
        raise ValueError("Remote secret has an invalid format.")
    return value


def generate_secret() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def secret_digest(value: str) -> str:
    """Return bare SHA256 hex of the canonical ASCII TEXT, not decoded bytes."""
    return hashlib.sha256(validate_secret(value).encode("ascii")).hexdigest()

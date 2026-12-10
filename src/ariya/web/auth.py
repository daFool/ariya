"""HTTP Basic Authentication verification helper."""

from __future__ import annotations

import base64
import binascii
import hmac


def verify_basic_auth_header(
    authorization_header: str | None,
    expected_username: str,
    expected_password: str,
) -> bool:
    """Validate an HTTP Authorization Basic header using constant-time comparison."""
    if not authorization_header:
        return False

    parts = authorization_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return False

    try:
        decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False

    username, separator, password = decoded.partition(":")
    if not separator:
        return False

    user_ok = hmac.compare_digest(username.encode("utf-8"), expected_username.encode("utf-8"))
    pass_ok = hmac.compare_digest(password.encode("utf-8"), expected_password.encode("utf-8"))
    return user_ok and pass_ok

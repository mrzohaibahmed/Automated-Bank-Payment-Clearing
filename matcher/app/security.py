"""Webhook authentication: HMAC-SHA256 signature + timestamp freshness.

Signed message = X-Timestamp + "." + raw request body.
X-Signature    = lowercase hex HMAC-SHA256 of that, with the bank's secret.
Including the timestamp in the signature means an old message can't be
replayed with a new timestamp.
"""

import hashlib
import hmac
import time

from .config import TIMESTAMP_TOLERANCE_SECONDS


class AuthError(Exception):
    """The call is not trusted. `code` is a short reason for logs and the response."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    return hmac.new(secret, timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


def verify(secret: bytes | None, timestamp: str | None, signature: str | None, body: bytes,
           now: float | None = None) -> None:
    """Raise AuthError unless the signature is valid and the timestamp is fresh."""
    if secret is None:
        raise AuthError("BANK_NOT_CONFIGURED", "No secret is configured for this bank")
    if not timestamp or not signature:
        raise AuthError("MISSING_HEADERS", "X-Timestamp and X-Signature are required")
    if not timestamp.isdigit() or len(timestamp) > 12:
        raise AuthError("BAD_TIMESTAMP", "X-Timestamp must be Unix seconds")
    expected = sign(secret, timestamp, body)
    if not hmac.compare_digest(expected, signature.strip().lower()):
        raise AuthError("BAD_SIGNATURE", "Signature does not match")
    age = (time.time() if now is None else now) - int(timestamp)
    if abs(age) > TIMESTAMP_TOLERANCE_SECONDS:
        raise AuthError("STALE_TIMESTAMP",
                        f"Timestamp is {int(age)} s from now; limit is {TIMESTAMP_TOLERANCE_SECONDS} s")

"""Stripe webhook signature verification (scheme v1: HMAC-SHA256 over "<t>.<raw body>").

Implemented without the Stripe SDK so behaviour does not drift with SDK releases.
Supports several secrets at once, which is what Stripe's secret rolling requires.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Sequence

from reconciler.domain.errors import SignatureVerificationError

DEFAULT_TOLERANCE_SECONDS = 300


def compute_signature(secret: str, timestamp: int, payload: bytes) -> str:
    signed_payload = str(timestamp).encode("ascii") + b"." + payload
    return hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()


def build_header(secret: str, timestamp: int, payload: bytes) -> str:
    """Builds a header exactly as Stripe sends it. Used by tests and local tooling."""
    return f"t={timestamp},v1={compute_signature(secret, timestamp, payload)}"


def _parse_header(header: str) -> tuple[int, list[str]]:
    timestamp: int | None = None
    signatures: list[str] = []
    for item in header.split(","):
        key, sep, value = item.strip().partition("=")
        if not sep:
            continue
        if key == "t":
            try:
                timestamp = int(value)
            except ValueError as exc:
                raise SignatureVerificationError("Invalid timestamp in Stripe-Signature") from exc
        elif key == "v1":
            signatures.append(value)
    if timestamp is None:
        raise SignatureVerificationError("No timestamp in Stripe-Signature")
    if not signatures:
        raise SignatureVerificationError("No v1 signature in Stripe-Signature")
    return timestamp, signatures


def verify_signature(
    payload: bytes,
    header: str | None,
    secrets: Sequence[str],
    now: int,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
) -> None:
    """Raises SignatureVerificationError unless the payload was signed by one of `secrets`."""
    if not secrets:
        raise SignatureVerificationError("No webhook secret configured")
    if not header:
        raise SignatureVerificationError("Missing Stripe-Signature header")

    timestamp, received = _parse_header(header)
    if abs(now - timestamp) > tolerance_seconds:
        raise SignatureVerificationError("Timestamp outside tolerance window")

    for secret in secrets:
        expected = compute_signature(secret, timestamp, payload)
        for candidate in received:
            if hmac.compare_digest(expected, candidate):
                return
    raise SignatureVerificationError("No matching signature")

from __future__ import annotations

import pytest

from reconciler.domain.errors import SignatureVerificationError
from reconciler.domain.signature import build_header, compute_signature, verify_signature

SECRET = "whsec_primary"
PAYLOAD = b'{"id":"evt_1","object":"event"}'
NOW = 1_764_547_200


def test_valid_signature_passes() -> None:
    verify_signature(PAYLOAD, build_header(SECRET, NOW, PAYLOAD), [SECRET], now=NOW)


def test_tampered_payload_rejected() -> None:
    header = build_header(SECRET, NOW, PAYLOAD)
    with pytest.raises(SignatureVerificationError):
        verify_signature(PAYLOAD + b" ", header, [SECRET], now=NOW)


def test_wrong_secret_rejected() -> None:
    header = build_header("whsec_other", NOW, PAYLOAD)
    with pytest.raises(SignatureVerificationError):
        verify_signature(PAYLOAD, header, [SECRET], now=NOW)


@pytest.mark.parametrize("skew", [301, -301])
def test_timestamp_outside_tolerance_rejected(skew: int) -> None:
    header = build_header(SECRET, NOW, PAYLOAD)
    with pytest.raises(SignatureVerificationError):
        verify_signature(PAYLOAD, header, [SECRET], now=NOW + skew, tolerance_seconds=300)


@pytest.mark.parametrize("header", [None, "", "garbage", "t=abc,v1=00", f"t={NOW}", "v1=deadbeef"])
def test_missing_or_malformed_header_rejected(header: str | None) -> None:
    with pytest.raises(SignatureVerificationError):
        verify_signature(PAYLOAD, header, [SECRET], now=NOW)


def test_rolled_secret_accepted() -> None:
    header = build_header("whsec_new", NOW, PAYLOAD)
    verify_signature(PAYLOAD, header, ["whsec_old", "whsec_new"], now=NOW)


def test_any_matching_v1_among_several_accepted() -> None:
    valid = compute_signature(SECRET, NOW, PAYLOAD)
    header = f"t={NOW},v1={'0' * 64},v0=ignored,v1={valid}"
    verify_signature(PAYLOAD, header, [SECRET], now=NOW)


def test_no_secret_configured_rejected() -> None:
    with pytest.raises(SignatureVerificationError):
        verify_signature(PAYLOAD, build_header(SECRET, NOW, PAYLOAD), [], now=NOW)

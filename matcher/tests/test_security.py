"""Every security check on POST /webhooks/{bank}.

For each rejection: the right HTTP status and code, a REJECTED console log
line, and Oracle never asked (so it never reached matching).
"""

import time

import pytest

from app import webhooks
from app.config import MAX_BODY_BYTES
from app.security import AuthError, sign, verify

VALID_ABL = (b'{"txnRef":"ABL-DS-55101","accountNumber":"1001001001","accountType":"CD",'
             b'"amount":"750000.00","currency":"PKR","type":"CREDIT","chequeNo":"10045871",'
             b'"draweeBank":"MCB","valueDate":"2026-12-09"}')


def post(client, slug, body, secret=None, ts=None, sig=None, headers=None):
    ts = str(int(time.time())) if ts is None else str(ts)
    h = {"X-Timestamp": ts, "Content-Type": "application/json"}
    if sig is None and secret is not None:
        sig = sign(secret, ts, body)
    if sig is not None:
        h["X-Signature"] = sig
    if headers is not None:
        h = headers
    return client.post(f"/webhooks/{slug}", content=body, headers=h)


@pytest.fixture
def oracle_calls(monkeypatch):
    """Records every attempt to decide (i.e. to read Oracle); answers like shadow mode."""
    calls = []

    def fake_decide(txn):
        calls.append(txn)
        return {"decision": "no_match", "reason": "test", "bank": txn.bank, "txn_id": txn.txn_id}
    monkeypatch.setattr(webhooks, "decide", fake_decide)
    return calls


def assert_rejected_and_not_matched(caplog, oracle_calls, code):
    assert oracle_calls == []
    assert any("REJECTED" in r.getMessage() and code in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- verify() unit tests
SECRET = b"s" * 32


def test_verify_accepts_a_valid_signature():
    ts = str(int(time.time()))
    verify(SECRET, ts, sign(SECRET, ts, b"{}"), b"{}")


@pytest.mark.parametrize("age, ok", [(0, True), (299, True), (-299, True), (301, False), (-301, False)])
def test_verify_timestamp_window_is_5_minutes_each_way(age, ok):
    now = 2_000_000_000
    ts = str(now - age)
    if ok:
        verify(SECRET, ts, sign(SECRET, ts, b"{}"), b"{}", now=now)
    else:
        with pytest.raises(AuthError) as e:
            verify(SECRET, ts, sign(SECRET, ts, b"{}"), b"{}", now=now)
        assert e.value.code == "STALE_TIMESTAMP"


def test_signature_covers_the_timestamp():
    """Re-using a signature with a new timestamp (a replay) fails."""
    old = str(int(time.time()) - 600)
    sig = sign(SECRET, old, b"{}")
    with pytest.raises(AuthError) as e:
        verify(SECRET, str(int(time.time())), sig, b"{}")
    assert e.value.code == "BAD_SIGNATURE"


# ---------------------------------------------------------------- endpoint
def test_valid_call_is_accepted(client, bank_secrets, oracle_calls):
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"])
    assert r.status_code == 200 and r.json()["decision"] == "no_match"
    assert [t.txn_id for t in oracle_calls] == ["ABL-DS-55101"]


def test_unknown_bank_is_rejected(client, caplog, oracle_calls, bank_secrets):
    r = post(client, "scb", VALID_ABL, bank_secrets["ABL"])
    assert (r.status_code, r.json()["code"]) == (404, "UNKNOWN_BANK")
    assert_rejected_and_not_matched(caplog, oracle_calls, "UNKNOWN_BANK")


def test_bad_signature_is_rejected(client, caplog, oracle_calls):
    r = post(client, "abl", VALID_ABL, b"wrong-secret-wrong-secret-wrong!")
    assert (r.status_code, r.json()["code"]) == (401, "BAD_SIGNATURE")
    assert_rejected_and_not_matched(caplog, oracle_calls, "BAD_SIGNATURE")


def test_another_banks_secret_is_rejected(client, caplog, oracle_calls, bank_secrets):
    r = post(client, "abl", VALID_ABL, bank_secrets["HBL"])
    assert (r.status_code, r.json()["code"]) == (401, "BAD_SIGNATURE")


def test_tampered_body_is_rejected(client, caplog, oracle_calls, bank_secrets):
    ts = str(int(time.time()))
    sig = sign(bank_secrets["ABL"], ts, VALID_ABL)
    tampered = VALID_ABL.replace(b"750000.00", b"950000.00")
    r = post(client, "abl", tampered, ts=ts, sig=sig)
    assert (r.status_code, r.json()["code"]) == (401, "BAD_SIGNATURE")
    assert_rejected_and_not_matched(caplog, oracle_calls, "BAD_SIGNATURE")


def test_old_timestamp_is_rejected(client, caplog, oracle_calls, bank_secrets):
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"], ts=int(time.time()) - 301)
    assert (r.status_code, r.json()["code"]) == (401, "STALE_TIMESTAMP")
    assert_rejected_and_not_matched(caplog, oracle_calls, "STALE_TIMESTAMP")


def test_future_timestamp_is_rejected(client, caplog, oracle_calls, bank_secrets):
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"], ts=int(time.time()) + 301)
    assert (r.status_code, r.json()["code"]) == (401, "STALE_TIMESTAMP")


def test_non_numeric_timestamp_is_rejected(client, caplog, oracle_calls, bank_secrets):
    r = post(client, "abl", VALID_ABL, sig="00", ts="yesterday")
    assert (r.status_code, r.json()["code"]) == (401, "BAD_TIMESTAMP")


def test_missing_signature_is_rejected(client, caplog, oracle_calls):
    r = post(client, "abl", VALID_ABL, headers={"X-Timestamp": str(int(time.time()))})
    assert (r.status_code, r.json()["code"]) == (401, "MISSING_HEADERS")
    assert_rejected_and_not_matched(caplog, oracle_calls, "MISSING_HEADERS")


def test_missing_timestamp_is_rejected(client, caplog, oracle_calls, bank_secrets):
    r = post(client, "abl", VALID_ABL, headers={"X-Signature": "ab" * 32})
    assert (r.status_code, r.json()["code"]) == (401, "MISSING_HEADERS")


def test_bank_without_configured_secret_is_rejected(client, caplog, oracle_calls, monkeypatch, bank_secrets):
    monkeypatch.delenv("BANK_SECRET_ABL")
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"])
    assert (r.status_code, r.json()["code"]) == (401, "BANK_NOT_CONFIGURED")
    assert_rejected_and_not_matched(caplog, oracle_calls, "BANK_NOT_CONFIGURED")


def test_too_short_secret_counts_as_not_configured(client, caplog, oracle_calls, monkeypatch):
    monkeypatch.setenv("BANK_SECRET_ABL", "short")
    r = post(client, "abl", VALID_ABL, b"short")
    assert (r.status_code, r.json()["code"]) == (401, "BANK_NOT_CONFIGURED")


def test_oversized_body_is_rejected(client, caplog, oracle_calls, bank_secrets):
    big = b'{"x":"' + b"a" * MAX_BODY_BYTES + b'"}'
    r = post(client, "abl", big, bank_secrets["ABL"])
    assert (r.status_code, r.json()["code"]) == (413, "TOO_LARGE")
    assert_rejected_and_not_matched(caplog, oracle_calls, "TOO_LARGE")


def test_signed_but_unreadable_payload_is_rejected(client, caplog, oracle_calls, bank_secrets):
    body = b'{"txnRef":"ABL-1","accountNumber":"1001001001"}'
    r = post(client, "abl", body, bank_secrets["ABL"])
    assert (r.status_code, r.json()["code"]) == (400, "BAD_PAYLOAD")
    assert_rejected_and_not_matched(caplog, oracle_calls, "BAD_PAYLOAD")


def test_rejection_logs_the_raw_body(client, caplog, oracle_calls):
    post(client, "abl", VALID_ABL, b"wrong-secret-wrong-secret-wrong!")
    line = [r.getMessage() for r in caplog.records if "REJECTED" in r.getMessage()][-1]
    assert "bank='ABL'" in line and "ABL-DS-55101" in line


def test_chunked_oversized_body_is_rejected_without_reading_it_all(client, caplog, oracle_calls,
                                                                   bank_secrets):
    """No Content-Length (chunked): the limit is enforced while reading."""
    def chunks():
        for _ in range(MAX_BODY_BYTES // 1024 + 2):
            yield b"a" * 1024
    r = client.post("/webhooks/abl", content=chunks(), headers={"X-Timestamp": "1"})
    assert (r.status_code, r.json()["code"]) == (413, "TOO_LARGE")
    assert_rejected_and_not_matched(caplog, oracle_calls, "TOO_LARGE")


def test_unknown_bank_with_oversized_body_is_still_404(client, caplog, oracle_calls):
    r = client.post("/webhooks/scb", content=b"a" * (MAX_BODY_BYTES + 1))
    assert (r.status_code, r.json()["code"]) == (404, "UNKNOWN_BANK")


def test_bank_name_in_the_path_cannot_forge_a_log_line(client, caplog, oracle_calls):
    client.post("/webhooks/x%0AFAKE%20DECISION", content=b"{}")
    lines = [r.getMessage() for r in caplog.records if "REJECTED" in r.getMessage()]
    assert lines and all("\n" not in m for m in lines) and "FAKE" in lines[-1]


def test_health_discloses_nothing(client, monkeypatch, caplog):
    from app import db

    def down():
        raise RuntimeError("ORA-12541: no listener at ebstest-db.company.local:1521")
    monkeypatch.setattr(db, "current_settings", down)
    r = client.get("/health")
    assert (r.status_code, r.json()) == (503, {"status": "degraded"})
    assert any("ORA-12541" in rec.getMessage() for rec in caplog.records)


def test_signed_absurd_amount_is_400_not_500(client, caplog, oracle_calls, bank_secrets):
    body = VALID_ABL.replace(b'"750000.00"', b'"1E+40"')
    r = post(client, "abl", body, bank_secrets["ABL"])
    assert (r.status_code, r.json()["code"]) == (400, "BAD_PAYLOAD")
    assert_rejected_and_not_matched(caplog, oracle_calls, "BAD_PAYLOAD")


def test_signed_fields_cannot_forge_a_log_line(client, caplog, oracle_calls, bank_secrets):
    import logging
    body = VALID_ABL.replace(b'"ABL-DS-55101"', b'"ABL-1\\nFAKE DECISION"')
    with caplog.at_level(logging.INFO, logger="matcher.webhooks"):
        r = post(client, "abl", body, bank_secrets["ABL"])
    assert r.status_code == 200
    received = [m for m in caplog.messages if m.startswith("RECEIVED")]
    assert received and all("\n" not in m for m in received) and "FAKE" in received[-1]

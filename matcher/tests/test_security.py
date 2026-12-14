"""Every security check on POST /webhooks/{bank}.

For each rejection: the right HTTP status and code, a REJECTED audit row,
and nothing saved to BANK_TXNS (so it never reached matching).
"""

import time

import pytest

from app import db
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


def assert_rejected_and_not_saved(db_path, code):
    conn = db.connect(db_path)
    try:
        rejected = db.audit_by_action(conn, "REJECTED")
        assert rejected and rejected[-1]["reason"].startswith(code)
        assert db.count_rows(conn, "bank_txns") == 1          # only the seed's historical txn
        assert db.get_collection(conn, "COL-10001")["status"] == "REMITTED"
    finally:
        conn.close()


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
def test_valid_call_is_accepted(client, bank_secrets):
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"])
    assert r.status_code == 200 and r.json()["decision"] == "CLEARED"


def test_unknown_bank_is_rejected(client, db_path, bank_secrets):
    r = post(client, "mcb", VALID_ABL, bank_secrets["ABL"])
    assert (r.status_code, r.json()["code"]) == (404, "UNKNOWN_BANK")
    assert_rejected_and_not_saved(db_path, "UNKNOWN_BANK")


def test_bad_signature_is_rejected(client, db_path):
    r = post(client, "abl", VALID_ABL, b"wrong-secret-wrong-secret-wrong!")
    assert (r.status_code, r.json()["code"]) == (401, "BAD_SIGNATURE")
    assert_rejected_and_not_saved(db_path, "BAD_SIGNATURE")


def test_another_banks_secret_is_rejected(client, db_path, bank_secrets):
    r = post(client, "abl", VALID_ABL, bank_secrets["HBL"])
    assert (r.status_code, r.json()["code"]) == (401, "BAD_SIGNATURE")


def test_tampered_body_is_rejected(client, db_path, bank_secrets):
    ts = str(int(time.time()))
    sig = sign(bank_secrets["ABL"], ts, VALID_ABL)
    tampered = VALID_ABL.replace(b"750000.00", b"950000.00")
    r = post(client, "abl", tampered, ts=ts, sig=sig)
    assert (r.status_code, r.json()["code"]) == (401, "BAD_SIGNATURE")
    assert_rejected_and_not_saved(db_path, "BAD_SIGNATURE")


def test_old_timestamp_is_rejected(client, db_path, bank_secrets):
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"], ts=int(time.time()) - 301)
    assert (r.status_code, r.json()["code"]) == (401, "STALE_TIMESTAMP")
    assert_rejected_and_not_saved(db_path, "STALE_TIMESTAMP")


def test_future_timestamp_is_rejected(client, db_path, bank_secrets):
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"], ts=int(time.time()) + 301)
    assert (r.status_code, r.json()["code"]) == (401, "STALE_TIMESTAMP")


def test_non_numeric_timestamp_is_rejected(client, db_path, bank_secrets):
    r = post(client, "abl", VALID_ABL, sig="00", ts="yesterday")
    assert (r.status_code, r.json()["code"]) == (401, "BAD_TIMESTAMP")


def test_missing_signature_is_rejected(client, db_path):
    r = post(client, "abl", VALID_ABL, headers={"X-Timestamp": str(int(time.time()))})
    assert (r.status_code, r.json()["code"]) == (401, "MISSING_HEADERS")
    assert_rejected_and_not_saved(db_path, "MISSING_HEADERS")


def test_missing_timestamp_is_rejected(client, db_path, bank_secrets):
    r = post(client, "abl", VALID_ABL, headers={"X-Signature": "ab" * 32})
    assert (r.status_code, r.json()["code"]) == (401, "MISSING_HEADERS")


def test_bank_without_configured_secret_is_rejected(client, db_path, monkeypatch, bank_secrets):
    monkeypatch.delenv("BANK_SECRET_ABL")
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"])
    assert (r.status_code, r.json()["code"]) == (401, "BANK_NOT_CONFIGURED")
    assert_rejected_and_not_saved(db_path, "BANK_NOT_CONFIGURED")


def test_too_short_secret_counts_as_not_configured(client, db_path, monkeypatch):
    monkeypatch.setenv("BANK_SECRET_ABL", "short")
    r = post(client, "abl", VALID_ABL, b"short")
    assert (r.status_code, r.json()["code"]) == (401, "BANK_NOT_CONFIGURED")


def test_oversized_body_is_rejected(client, db_path, bank_secrets):
    big = b'{"x":"' + b"a" * MAX_BODY_BYTES + b'"}'
    r = post(client, "abl", big, bank_secrets["ABL"])
    assert (r.status_code, r.json()["code"]) == (413, "TOO_LARGE")
    assert_rejected_and_not_saved(db_path, "TOO_LARGE")


def test_signed_but_unreadable_payload_is_rejected(client, db_path, bank_secrets):
    body = b'{"txnRef":"ABL-1","accountNumber":"1001001001"}'
    r = post(client, "abl", body, bank_secrets["ABL"])
    assert (r.status_code, r.json()["code"]) == (400, "BAD_PAYLOAD")
    assert_rejected_and_not_saved(db_path, "BAD_PAYLOAD")


def test_rejection_logs_the_raw_body(client, db_path):
    post(client, "abl", VALID_ABL, b"wrong-secret-wrong-secret-wrong!")
    conn = db.connect(db_path)
    try:
        row = db.audit_by_action(conn, "REJECTED")[-1]
        assert row["raw_message"] == VALID_ABL.decode() and row["bank"] == "ABL"
    finally:
        conn.close()

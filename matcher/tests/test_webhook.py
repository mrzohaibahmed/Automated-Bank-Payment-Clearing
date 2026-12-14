"""Valid webhook calls: saved, matched, answered; repeats and concurrent retries are safe."""

import threading
import time

from app import db
from app.clearing import process_with_retry
from app.adapters import to_bank_txn
from app.security import sign

from test_security import VALID_ABL, post


def test_valid_message_is_saved_matched_and_answered(client, db_path, bank_secrets):
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"])
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "processed"
    assert (body["decision"], body["col_no"], body["txn_id"]) == ("CLEARED", "COL-10001", "ABL-DS-55101")
    conn = db.connect(db_path)
    try:
        stored = db.get_bank_txn(conn, "ABL", "ABL-DS-55101")
        assert stored["raw_payload"] == VALID_ABL.decode()     # raw payload saved exactly
        assert stored["match_status"] == "CLEARED"
    finally:
        conn.close()


def test_review_decision_is_returned(client, bank_secrets):
    body = VALID_ABL.replace(b"750000.00", b"750000.01")
    r = post(client, "abl", body, bank_secrets["ABL"])
    assert r.status_code == 200
    assert (r.json()["decision"], r.json()["reason_code"]) == ("REVIEW", "NO_MATCH")


def test_repeat_message_returns_200_duplicate(client, db_path, bank_secrets):
    assert post(client, "abl", VALID_ABL, bank_secrets["ABL"]).json()["status"] == "processed"
    r = post(client, "abl", VALID_ABL, bank_secrets["ABL"])          # bank retries
    assert r.status_code == 200 and r.json()["status"] == "duplicate"
    conn = db.connect(db_path)
    try:
        assert db.count_rows(conn, "bank_txns") == 2                 # seed txn + this one, once
    finally:
        conn.close()


def test_same_key_different_content_returns_200_duplicate_with_high_review(client, db_path, bank_secrets):
    post(client, "abl", VALID_ABL, bank_secrets["ABL"])
    changed = VALID_ABL.replace(b"750000.00", b"1.00")
    r = post(client, "abl", changed, bank_secrets["ABL"])
    assert r.status_code == 200
    assert (r.json()["status"], r.json()["reason_code"], r.json()["priority"]) == \
           ("duplicate", "DUPLICATE_DIFFERENT_CONTENT", "HIGH")


def test_concurrent_retries_process_exactly_once(db_path, monkeypatch):
    """Several deliveries of the same message at the same moment: one clears, the rest are duplicates."""
    monkeypatch.setenv("SQLITE_PATH", str(db_path))
    txn = to_bank_txn("ABL", VALID_ABL)
    results, errors = [], []
    start = threading.Barrier(5)

    def deliver():
        try:
            start.wait()
            results.append(process_with_retry(txn, attempts=10).outcome)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=deliver) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(results) == ["CLEARED"] + ["DUPLICATE"] * 4
    conn = db.connect(db_path)
    try:
        assert db.get_collection(conn, "COL-10001")["status"] == "CLEARED"
        assert conn.execute("SELECT COUNT(*) FROM bank_txns WHERE txn_id = 'ABL-DS-55101'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'CLEARED'").fetchone()[0] == 1
    finally:
        conn.close()


def test_response_is_fast(client, bank_secrets):
    ts = str(int(time.time()))
    start = time.perf_counter()
    r = client.post("/webhooks/abl", content=VALID_ABL,
                    headers={"X-Timestamp": ts, "X-Signature": sign(bank_secrets["ABL"], ts, VALID_ABL)})
    elapsed = time.perf_counter() - start
    assert r.status_code == 200 and elapsed < 1.0

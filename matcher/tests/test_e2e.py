"""End to end: a real matcher server + the fake bank's full scenario."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from app import db, fakebank

MATCHER_DIR = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live_matcher(db_path, bank_secrets, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(db_path))
    port = _free_port()
    env = dict(os.environ)          # carries SQLITE_PATH and the test bank secrets
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=MATCHER_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(f"{url}/health", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if proc.poll() is not None:
                raise RuntimeError(proc.stdout.read().decode())
            time.sleep(0.1)
        else:
            raise RuntimeError("matcher did not start")
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_full_scenario_end_to_end(live_matcher, db_path, capsys):
    conn = db.connect(db_path)
    try:
        cases = fakebank.scenario_cases(conn)
    finally:
        conn.close()
    fakebank.run_cases(live_matcher, cases)
    with capsys.disabled():
        print()
        fakebank.print_table(cases, check=True)
    failed = [(c.label, c.expected_label, c.got_label) for c in cases if not c.ok]
    assert failed == []

    # Rejected calls never reached matching: only accepted messages are in BANK_TXNS
    conn = db.connect(db_path)
    try:
        accepted = sum(1 for c in cases if c.got_http == 200 and c.got.get("status") == "processed")
        assert db.count_rows(conn, "bank_txns") == 1 + accepted      # + the seed's historical txn
        assert len(db.audit_by_action(conn, "REJECTED")) == sum(1 for c in cases if c.got_http != 200)
    finally:
        conn.close()

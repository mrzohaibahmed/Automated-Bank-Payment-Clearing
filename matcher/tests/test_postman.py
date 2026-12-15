"""The Postman collection: no secrets, and its signing script accepted by the real webhook
(the script runs in Node.js with a small pm/CryptoJS stand-in; Oracle is not called)."""

import json
import re
import shutil
import subprocess
from datetime import date
from decimal import Decimal

import pytest

from app import webhooks
from app.config import REPO_ROOT

COLLECTION = REPO_ROOT / "postman" / "collection.json"
ENVIRONMENT = REPO_ROOT / "postman" / "environment.example.json"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js not installed")


def test_postman_files_hold_no_secrets():
    collection = json.loads(COLLECTION.read_text(encoding="utf-8"))
    environment = json.loads(ENVIRONMENT.read_text(encoding="utf-8"))
    assert len(collection["item"]) == 11
    secrets = [v for v in environment["values"] if v["key"].startswith("BANK_SECRET_")]
    assert len(secrets) == 7 and all(v["value"] == "" and v["type"] == "secret" for v in secrets)
    assert "BANK_SECRET_" not in json.dumps(collection["item"])


NODE_SHIM = r"""
const crypto = require("crypto");
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
let body = input.body;
const headers = {}, vars = {};
const pm = {
  request: {url: {path: input.path},
            body: {get raw() { return body; }, update(s) { body = s; }},
            headers: {upsert(h) { headers[h.key] = h.value; }}},
  environment: {get(k) { return input.env[k]; }},
  info: {requestName: input.name},
  variables: {set(k, v) { vars[k] = v; }, get(k) { return vars[k]; },
              replaceIn(s) { return s.replace(/\{\{([^{}]+)\}\}/g, (m, k) => k in vars ? vars[k] : m); }},
};
const CryptoJS = {
  HmacSHA256(msg, key) {
    const h = crypto.createHmac("sha256", Buffer.from(key, "utf8")).update(Buffer.from(msg, "utf8"));
    return {toString(enc) { if (enc !== "hex") throw new Error("hex expected"); return h.digest("hex"); }};
  },
  enc: {Hex: "hex"},
};
try { new Function("pm", "CryptoJS", input.script)(pm, CryptoJS); }
catch (e) { process.stdout.write(JSON.stringify({error: e.message})); process.exit(0); }
process.stdout.write(JSON.stringify({body, headers}));
"""


def _run_pre_request(item, env, script):
    req = item["request"]
    out = subprocess.run(["node", "-e", NODE_SHIM], capture_output=True, text=True, encoding="utf-8",
                         input=json.dumps({"script": script, "body": req["body"]["raw"], "name": item["name"],
                                           "path": req["url"]["path"], "env": env}), timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.fixture
def seen(monkeypatch):
    got = []

    def fake_decide(txn):
        got.append(txn)
        return {"decision": "no_match", "reason": "test"}
    monkeypatch.setattr(webhooks, "decide", fake_decide)
    return got


@needs_node
@pytest.mark.parametrize("cheque", ["10045871", ""])
def test_every_request_is_signed_and_read_correctly(client, bank_secrets, seen, cheque):
    collection = json.loads(COLLECTION.read_text(encoding="utf-8"))
    script = "\n".join(collection["event"][0]["script"]["exec"])
    env = {f"BANK_SECRET_{b}": v.decode() for b, v in bank_secrets.items()}
    env.update(account_no="0123456789", account_type="PLS", amount="1234567.89",
               cheque_no=cheque, value_date="2026-12-09")
    for item in [i for i in collection["item"] if not i["name"].startswith("Case - ")]:
        got = _run_pre_request(item, env, script)
        assert "error" not in got, (item["name"], got)
        assert "{{" not in got["body"]
        assert re.fullmatch(r"\d{10}", got["headers"]["X-Timestamp"])
        r = client.post(item["request"]["url"]["raw"].replace("{{base_url}}", ""),
                        content=got["body"].encode("utf-8"),
                        headers={"Content-Type": "application/json", **got["headers"]})
        assert r.status_code == 200, (item["name"], r.text)
        t = seen[-1]
        assert (t.account_no, t.account_type, t.amount, t.cheque_no, t.value_date) == \
               ("0123456789", "PLS", Decimal("1234567.89"), cheque or None, date(2026, 12, 9)), item["name"]
    assert len({t.bank for t in seen}) == 7

    got = _run_pre_request(collection["item"][0], env, script)
    r = client.post("/webhooks/abl", content=got["body"].replace("1234567.89", "1234568.89").encode(),
                    headers={"Content-Type": "application/json", **got["headers"]})
    assert r.status_code == 401 and r.json()["code"] == "BAD_SIGNATURE"


@needs_node
def test_script_stops_without_the_secret_or_the_payment_values():
    collection = json.loads(COLLECTION.read_text(encoding="utf-8"))
    script = "\n".join(collection["event"][0]["script"]["exec"])
    assert "Set BANK_SECRET_UBL" in _run_pre_request(collection["item"][2], {}, script)["error"]
    env = {"BANK_SECRET_UBL": "x" * 64, "account_no": "1", "account_type": "CD", "amount": "750,000.00",
           "value_date": "2026-12-09"}
    assert "Set amount" in _run_pre_request(collection["item"][2], env, script)["error"]


@needs_node
def test_the_four_cases(client, bank_secrets, seen):
    collection = json.loads(COLLECTION.read_text(encoding="utf-8"))
    script = "\n".join(collection["event"][0]["script"]["exec"])
    env = {f"BANK_SECRET_{b}": v.decode() for b, v in bank_secrets.items()}
    env.update(account_no="0123456789", account_type="CD", amount="100.99", cheque_no="777",
               value_date="2026-12-09", cleared_amount="5000.00", cleared_cheque_no="555",
               cleared_value_date="2026-12-01")
    cases = {i["name"]: i for i in collection["item"] if i["name"].startswith("Case - ")}
    answers = {}
    for name, item in cases.items():
        got = _run_pre_request(item, env, script)
        assert "error" not in got, (name, got)
        r = client.post("/webhooks/abl", content=got["body"].encode(),
                        headers={"Content-Type": "application/json", **got["headers"]})
        answers[name] = (r.status_code, seen[-1] if r.status_code == 200 else None, r.json())
    code, t, _ = answers["Case - wrong amount (ABL)"]
    assert code == 200 and t.amount == Decimal("101.00")
    code, t, _ = answers["Case - duplicate (ABL)"]
    assert code == 200 and (t.amount, t.cheque_no, t.value_date) == (Decimal("5000.00"), "555", date(2026, 12, 1))
    code, _, body = answers["Case - bad signature (ABL)"]
    assert code == 401 and body["code"] == "BAD_SIGNATURE"
    code, t, _ = answers["Case - returned cheque (ABL)"]
    assert code == 200 and (t.txn_type, t.cheque_no) == ("RETURN", "777")
    assert len(seen) == 3                     # the bad signature never reached matching

"""Write the Postman collection and environment for testing the bank webhooks.

  python -m app.postman      -> postman/collection.json, postman/environment.example.json

One request per bank, with a sample body in that bank's own format (built by
the fake bank's encoders, so it is exactly what each adapter reads). Each
sample is a credit that matches one REMITTED demo record, so on fresh demo data
it clears that record.

The collection's pre-request script signs every request the way
app/security.py verifies it:
  X-Timestamp = Unix seconds now
  X-Signature = lowercase hex HMAC-SHA256(secret, X-Timestamp + "." + raw body)
The secret is read from the Postman environment variable BANK_SECRET_<BANK>.
The files contain no secrets.
"""

import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from . import db, fakebank
from .config import BANK_SLUGS, REPO_ROOT
from .matching import decide
from .models import BankTxn

OUT_DIR = REPO_ROOT / "postman"
COLLECTION_FILE = OUT_DIR / "collection.json"
ENVIRONMENT_FILE = OUT_DIR / "environment.example.json"
SCHEMA_URL = "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"

PRE_REQUEST = r"""// Signs the request exactly as the matcher verifies it (matcher/app/security.py):
//   X-Timestamp = Unix time in seconds
//   X-Signature = lowercase hex HMAC-SHA256(secret, X-Timestamp + "." + raw body)
// The secret comes from the environment variable BANK_SECRET_<BANK> (same name as in .env).
const BANKS = {abl: "ABL", ubl: "UBL", hbl: "HBL", js: "JS", meezan: "MEEZAN", bok: "BOK"};
const path = pm.request.url.path.filter(function (p) { return p; });
const slug = String(path[path.length - 1] || "").toLowerCase();
const bank = BANKS[slug];
if (!bank) {
    throw new Error("Unknown bank '" + slug + "' in the URL: use /webhooks/abl, ubl, hbl, js, meezan or bok");
}
const secretName = "BANK_SECRET_" + bank;
const secret = pm.environment.get(secretName);
if (!secret || secret.length < 32) {
    throw new Error("Set " + secretName + " in the selected Postman environment (copy it from .env)");
}

// A new transaction id (and message id) for every send. To test a duplicate,
// replace {{txn_id}} in the body with a fixed value and send twice.
function randomHex(n) {
    let s = "";
    for (let i = 0; i < n; i++) { s += "0123456789ABCDEF"[Math.floor(Math.random() * 16)]; }
    return s;
}
pm.variables.set("txn_id", bank + "-PM-" + randomHex(10));
pm.variables.set("msg_id", randomHex(8) + "-" + randomHex(4) + "-" + randomHex(4) + "-" + randomHex(12));

// Resolve {{variables}} now and send exactly the text that is signed.
const body = pm.variables.replaceIn(pm.request.body.raw);
pm.request.body.update(body);

const timestamp = Math.floor(Date.now() / 1000).toString();
const signature = CryptoJS.HmacSHA256(timestamp + "." + body, secret).toString(CryptoJS.enc.Hex);
pm.request.headers.upsert({key: "X-Timestamp", value: timestamp});
pm.request.headers.upsert({key: "X-Signature", value: signature});
"""

TESTS = r"""// Shows the matcher's answer in the Test Results tab.
pm.test("HTTP " + pm.response.code, function () {
    pm.expect(pm.response.code).to.be.oneOf([200]);
});
const r = pm.response.json();
pm.test("Decision: " + (r.decision || r.code) + (r.col_no ? " " + r.col_no : "")
        + (r.reason ? " - " + r.reason : (r.detail ? " - " + r.detail : "")), function () {});
"""


def _sample_records(conn) -> dict[str, object]:
    """For each bank, the first REMITTED demo record that a fresh credit would clear."""
    picks = {}
    for c in db.remitted_collections(conn):
        if c.remit_bank in picks:
            continue
        msg = fakebank.msg_for_record(c)
        msg = replace(msg, txn_id=f"{c.remit_bank}-PM-SAMPLE")
        txn = BankTxn(bank=msg.bank, txn_id=msg.txn_id, account_no=msg.account_no,
                      account_type=msg.account_type, amount=msg.amount, txn_type=msg.txn_type,
                      cheque_no=msg.cheque_no, value_date=msg.value_date)
        d = decide(txn, db.collections_for_account(conn, c.remit_bank, c.remit_account))
        if d.outcome == "CLEAR" and d.col_no == c.col_no:
            picks[c.remit_bank] = (c, msg)
    return picks


def body_text(msg) -> str:
    """The bank's JSON body, readable (indented), with {{txn_id}} / {{msg_id}} placeholders."""
    payload = fakebank.ENCODERS[msg.bank](replace(msg, txn_id="{{txn_id}}"))
    for key in ("event_id", "MsgId"):            # JS and Meezan message ids
        if key in payload:
            payload[key] = "{{msg_id}}"
    amt = None
    if msg.bank == "BOK":                        # BOK sends the amount as a bare JSON number
        amt, payload["amt"] = f"{payload['amt']:.2f}", "__AMT__"
    text = json.dumps(payload, indent=2)
    return text.replace('"__AMT__"', amt) if amt else text


def _lines(script: str) -> list[str]:
    return script.strip("\n").split("\n")


def build(conn) -> tuple[dict, dict]:
    picks = _sample_records(conn)
    items = []
    for slug, bank in BANK_SLUGS.items():
        c, msg = picks[bank]
        kind = f"cheque {c.cheque_no}" if c.payment_mode == "CHEQUE" else "cash"
        items.append({
            "name": f"{bank} - credit {msg.amount:,.2f} ({kind})",
            "request": {
                "method": "POST",
                "header": [{"key": "Content-Type", "value": "application/json"}],
                "body": {"mode": "raw", "raw": body_text(msg),
                         "options": {"raw": {"language": "json"}}},
                "url": {"raw": "{{base_url}}/webhooks/" + slug, "host": ["{{base_url}}"],
                        "path": ["webhooks", slug]},
                "description": (
                    f"{bank}'s own message format. On fresh demo data this credit matches "
                    f"exactly one REMITTED record, {c.col_no} ({c.customer}), account "
                    f"{c.remit_account} ({c.account_type}), so it clears. Sending it again uses "
                    f"a new txn_id: the record is then no longer REMITTED, so the answer is "
                    f"REVIEW / NO_MATCH. For EBS TEST, change the account, amount and value date "
                    f"to a real REMITTED receipt (python -m app.manage list-remitted); the answer "
                    f"is then WOULD_CLEAR (shadow mode) or CLEARED with an 'ebs' block showing the "
                    f"receipt's status before and after (write mode)."),
            },
        })
    collection = {
        "info": {
            "_postman_id": "6f1c2a52-6e4b-4d3c-9a7e-0b5c1d2e3f41",
            "name": "Payment Clearing - bank webhooks",
            "description": (
                "One signed webhook per bank. Select the 'Payment Clearing - local' environment "
                "and put each bank's secret (from .env) in its BANK_SECRET_<BANK> Current value. "
                "The collection's pre-request script adds X-Timestamp and X-Signature."),
            "schema": SCHEMA_URL,
        },
        "event": [
            {"listen": "prerequest", "script": {"type": "text/javascript", "exec": _lines(PRE_REQUEST)}},
            {"listen": "test", "script": {"type": "text/javascript", "exec": _lines(TESTS)}},
        ],
        "item": items,
    }
    environment = {
        "id": "0d3b7f9e-2c1a-4e8b-9f6d-5a4c3b2a1f00",
        "name": "Payment Clearing - local",
        "values": [{"key": "base_url", "value": "http://127.0.0.1:8000", "type": "default",
                    "enabled": True}]
                  + [{"key": f"BANK_SECRET_{bank}", "value": "", "type": "secret", "enabled": True}
                     for bank in BANK_SLUGS.values()],
        "_postman_variable_scope": "environment",
    }
    return collection, environment


def build_from_seed() -> tuple[dict, dict]:
    """Build on a throwaway copy of the demo data, so the real database is not needed."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "seed.sqlite"
        db.reset_database(path, keep_users=False)
        conn = db.connect(path)
        try:
            return build(conn)
        finally:
            conn.close()


def dumps(obj: dict) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    collection, environment = build_from_seed()
    OUT_DIR.mkdir(exist_ok=True)
    COLLECTION_FILE.write_text(dumps(collection), encoding="utf-8", newline="\n")
    ENVIRONMENT_FILE.write_text(dumps(environment), encoding="utf-8", newline="\n")
    print(f"Wrote {COLLECTION_FILE} ({len(collection['item'])} requests)")
    print(f"Wrote {ENVIRONMENT_FILE} (no secrets: fill them in inside Postman)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

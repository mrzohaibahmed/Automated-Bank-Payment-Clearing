"""The Postman collection: up to date, no secrets, and its signing script accepted by the
real webhook (the script is run in Node.js with a small pm/CryptoJS stand-in)."""

import json
import re
import shutil
import subprocess

import pytest

from app import postman


# ================================================================ Postman
def test_postman_files_are_up_to_date_and_hold_no_secrets():
    collection, environment = postman.build_from_seed()
    assert postman.COLLECTION_FILE.read_text(encoding="utf-8") == postman.dumps(collection), \
        "postman/collection.json is stale: run python -m app.postman"
    assert postman.ENVIRONMENT_FILE.read_text(encoding="utf-8") == postman.dumps(environment)
    assert len(collection["item"]) == 6
    secrets = [v for v in environment["values"] if v["key"].startswith("BANK_SECRET_")]
    assert len(secrets) == 6 and all(v["value"] == "" and v["type"] == "secret" for v in secrets)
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
                         input=json.dumps({"script": script, "body": req["body"]["raw"],
                                           "path": req["url"]["path"], "env": env}), timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js not installed")
def test_postman_requests_are_accepted_by_the_real_webhook(client, bank_secrets):
    collection = json.loads(postman.COLLECTION_FILE.read_text(encoding="utf-8"))
    script = "\n".join(collection["event"][0]["script"]["exec"])
    env = {f"BANK_SECRET_{b}": v.decode() for b, v in bank_secrets.items()}
    cleared = []
    for item in collection["item"]:
        got = _run_pre_request(item, env, script)
        assert "{{" not in got["body"]
        assert re.fullmatch(r"\d{10}", got["headers"]["X-Timestamp"])
        assert re.fullmatch(r"[0-9a-f]{64}", got["headers"]["X-Signature"])
        r = client.post(item["request"]["url"]["raw"].replace("{{base_url}}", ""),
                        content=got["body"].encode("utf-8"),
                        headers={"Content-Type": "application/json", **got["headers"]})
        assert r.status_code == 200, r.text
        assert r.json()["decision"] == "CLEARED", (item["name"], r.json())
        cleared.append(r.json()["col_no"])
    assert len(set(cleared)) == 6

    # A body changed after signing is refused
    got = _run_pre_request(collection["item"][0], env, script)
    r = client.post("/webhooks/abl", content=got["body"].replace("750000.00", "750001.00").encode(),
                    headers={"Content-Type": "application/json", **got["headers"]})
    assert r.status_code == 401 and r.json()["code"] == "BAD_SIGNATURE"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js not installed")
def test_postman_script_stops_without_the_secret():
    collection = json.loads(postman.COLLECTION_FILE.read_text(encoding="utf-8"))
    script = "\n".join(collection["event"][0]["script"]["exec"])
    got = _run_pre_request(collection["item"][1], {}, script)
    assert "Set BANK_SECRET_UBL" in got["error"]

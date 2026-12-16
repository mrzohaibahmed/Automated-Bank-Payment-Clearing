# Hosted TEST environment: rhombus.global/collections (MySQL)

A test copy of the payment matcher on the same cPanel server as the help desk. It has its **own MySQL
database** with test receipts, and **no Oracle at all**. The package doesn't contain the Oracle code, and the
app refuses to start if any `ORA_*` setting is present. Your real Oracle EBS TEST setup on your PC is
unchanged: there, `DB_BACKEND` is not set, so the app uses Oracle as before.

| | |
|---|---|
| Server folder | `~/payment-clearing-test/` (outside `public_html`) |
| App root | `~/payment-clearing-test/matcher` |
| Settings | `~/payment-clearing-test/.env` (written on the server, never uploaded) |
| Logs | `~/payment-clearing-test/logs/matcher.log` |
| Address | `https://rhombus.global/collections` |
| Python | 3.12 (created by `setup.sh`; it appears in cPanel → Setup Python App) |

## 1. Build the upload folder (on your PC)

Double-click **`make-hosted-release.bat`** in the project folder. It runs all tests, then creates
`release\payment-clearing-test\` and ends with **"Release ready"** (or **"RELEASE FAILED"** with the reason).

## 2. Upload with WinSCP

Log in with your **main cPanel FTP login**, the one you used for the help desk. The `collections@` FTP account
only sees its own folder. Use binary transfer mode.

1. In your home folder (the one that holds `public_html` and `helpdesk`), create **`payment-clearing-test`**.
2. Upload the **contents** of `release\payment-clearing-test\` into it, so that you get
   `~/payment-clearing-test/matcher/passenger_wsgi.py`.

## 3. Set everything up: one command

cPanel → **Terminal**:

```bash
bash ~/payment-clearing-test/setup.sh
```

It asks for the MySQL **database name, user and password** once. Everything else is automatic:

1. creates the Python app (Python 3.12) at `https://rhombus.global/collections`
2. installs the packages
3. writes `~/payment-clearing-test/.env`, readable only by your user. It holds the MySQL login, made-up
   test bank accounts (`9000000001` to `9000000007`) and **new random bank secrets**, never the real ones.
4. creates the tables. It refuses a database that already holds other tables, e.g. the help desk's.
5. adds test receipts dated today and prints what each one should give in Postman
6. restarts the app, checks `/collections/health`, and prints the bank secrets for Postman

It ends with **SETUP DONE** or shows the log lines that explain what went wrong. Running it again is safe: it
skips what is done and never overwrites `.env`. If it says *Access denied*, the MySQL user needs ALL
PRIVILEGES on the database (ask whoever created it).

## 4. Everyday commands

```bash
bash ~/payment-clearing-test/run.sh status     # test receipts and the last webhooks
bash ~/payment-clearing-test/run.sh reset      # fresh test receipts dated today
bash ~/payment-clearing-test/run.sh restart    # after uploading an update
bash ~/payment-clearing-test/run.sh log        # last lines of the app log
bash ~/payment-clearing-test/run.sh secrets    # bank secrets for Postman
```

## 5. Test with Postman

1. Import `postman/collection.json` (if not already) and `postman/environment.hosted.example.json`. Select the
   environment **"Payment Clearing - HOSTED TEST (MySQL)"**.
2. Copy the bank secrets into the environment's `BANK_SECRET_*` values (`bash ~/payment-clearing-test/run.sh secrets`).
3. Set `value_date` and `cleared_value_date` to the date `seed` printed (today).
4. Send **"ABL - credit"**. With the example values (account 9000000001, amount 1250000.00, cheque
   10000001) the answer is `"decision": "cleared"`, status REMITTED → CLEARED. Send it again: `duplicate`.

What each test receipt should give is printed by `seed`. Per bank account:

| amount | cheque_no | expected decision |
|---|---|---|
| 1250000.00 | 10000001 | `cleared` |
| 480000.00 | (empty) | `cleared` (cash) |
| 300000.00 | 2610000003 (the year's 2 digits + 10000003, as EBS often holds it) | `duplicate` (already CLEARED) |
| 100000.00 | (empty) | `ambiguous` (two receipts) |

Also try: **Case - wrong amount** → `no_match`, **Case - bad signature** → 401, **Case - returned cheque**
→ `reversal_needed`.

Every webhook is also stored in the `webhook_log` table (cPanel → phpMyAdmin).

The receipt tables have the EBS names, columns and types (`ar_cash_receipts_all`,
`ar_cash_receipt_history_all`, `ar_distributions_all`, `hz_cust_accounts`, `hz_parties`), and a clear writes
the rows the way EBS does: the REMITTED row's `current_record_flag` becomes NULL, a CLEARED row points back to
it, with a Dr CASH and a Cr REMITTANCE line. All ids and values are made up (org 101, users 5001 cashier /
5002 matcher, receipts 90000001 and up, receipt numbers 2099xxx, dealer codes 99000x).

## 6. Updating

Run `make-hosted-release.bat` again and upload the new `release\payment-clearing-test\` contents over the old ones
(the release has no `.env`, so the server's settings are kept). Then:

```bash
bash ~/payment-clearing-test/run.sh restart
```

## 7. Troubleshooting

| What you see | Where to look / what to do |
|---|---|
| `/collections/health` → 503 or `"degraded"` | `bash ~/payment-clearing-test/run.sh log`: the `REFUSING TO START` line says why |
| `Oracle settings are set` | remove every `ORA_*` / `ALLOW_EBS_WRITE` / `EBS_*` line from `.env` |
| `not marked as the matcher's TEST database` | run `setup.sh` again |
| Postman gets an HTML page / 403 from Cloudflare | Cloudflare's bot protection is blocking the POST; allow `/collections/*` in Cloudflare (Security → WAF) |
| 401 `BAD_SIGNATURE` on every request | the Postman `BANK_SECRET_*` differs from `.env`, or the PC clock is off by more than 5 minutes |

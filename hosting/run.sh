#!/bin/bash
# Everyday commands for the hosted TEST environment, from the cPanel Terminal:
#     bash ~/payment-clearing-test/run.sh status     test receipts and the last webhooks
#     bash ~/payment-clearing-test/run.sh reset      fresh test receipts dated today
#     bash ~/payment-clearing-test/run.sh restart    restart the app (after uploading an update)
#     bash ~/payment-clearing-test/run.sh log        last lines of the app log
#     bash ~/payment-clearing-test/run.sh secrets    the bank secrets for Postman + the test page password
set -eo pipefail

ROOT="$HOME/payment-clearing-test"
APP_ROOT="payment-clearing-test/matcher"
# shellcheck disable=SC1091
source "$HOME/virtualenv/$APP_ROOT/3.12/bin/activate"
cd "$ROOT/matcher"

case "$1" in
    status)  python -m app.manage_mysql status ;;
    reset)   python -m app.manage_mysql seed --reset ;;
    restart) pip install -q --disable-pip-version-check --only-binary=:all: -r requirements-hosted.txt
             cloudlinux-selector restart --json --interpreter python --app-root "$APP_ROOT" >/dev/null
             sleep 3
             echo "health: $(curl -s https://rhombus.global/collections/health)" ;;
    log)     tail -n 40 "$ROOT/logs/matcher.log" ;;
    secrets) grep -E '^(BANK_SECRET_|TEST_PAGE_PASSWORD)' "$ROOT/.env" ;;
    *)       sed -n '2,7p' "$0" | sed 's/^# //'; exit 2 ;;
esac

#!/bin/bash
# One-time setup of the hosted TEST environment (MySQL, no Oracle), from the cPanel Terminal:
#     bash ~/payment-clearing-test/setup.sh
# Safe to run again: it skips what is already done and never overwrites .env.
set -eo pipefail

ROOT="$HOME/payment-clearing-test"
APP_ROOT="payment-clearing-test/matcher"
VERSION="3.12"
URL="https://rhombus.global/collections"
VENV="$HOME/virtualenv/$APP_ROOT/$VERSION"

step() { echo; echo "=== $*"; }
fail() { echo; echo "SETUP STOPPED: $*"; exit 1; }

[ -f "$ROOT/matcher/passenger_wsgi.py" ] || fail "Upload the files first: $ROOT/matcher/passenger_wsgi.py is missing."
command -v cloudlinux-selector >/dev/null || fail "cloudlinux-selector is not available on this server."
mkdir -p "$ROOT/logs"

step "1/6 Python app at $URL"
if [ -d "$VENV" ]; then
    echo "already exists"
else
    cloudlinux-selector get --json --interpreter python | grep -q "\"$VERSION" \
        || fail "Python $VERSION is not offered on this server."
    cloudlinux-selector create --json --interpreter python --version "$VERSION" \
        --app-root "$APP_ROOT" --domain rhombus.global --app-uri collections \
        --app-mode production --startup-file passenger_wsgi.py --entry-point application
    echo
fi

step "2/6 Packages"
# shellcheck disable=SC1091
source "$VENV/bin/activate"
cd "$ROOT/matcher"
pip install -q --disable-pip-version-check --only-binary=:all: -r requirements-hosted.txt
echo "installed"

step "3/6 Settings ($ROOT/.env)"
if [ -f "$ROOT/.env" ]; then echo "already there (kept)"; else python -m app.manage_mysql make-env; fi

step "4/6 Tables"
python -m app.manage_mysql setup

step "5/6 Test receipts"
python -m app.manage_mysql seed || echo "(kept the existing test receipts; to start again: bash $ROOT/run.sh reset)"

step "6/6 Start"
python -m app.manage_mysql check
cloudlinux-selector restart --json --interpreter python --app-root "$APP_ROOT" >/dev/null
sleep 3
health=$(curl -s "$URL/health" || true)
echo "$URL/health -> $health"

echo
if [ "$health" = '{"status":"ok"}' ]; then
    echo "SETUP DONE."
    echo "Test page: $URL/test   (user name: test, password: TEST_PAGE_PASSWORD below)"
    grep -E '^TEST_PAGE_PASSWORD' "$ROOT/.env" || echo "  (no TEST_PAGE_PASSWORD in .env: add one of 16+ characters to use the page)"
    echo "Bank secrets for Postman:"
    grep '^BANK_SECRET_' "$ROOT/.env"
else
    echo "The app did not answer ok. Last log lines:"
    tail -n 15 "$ROOT/logs/matcher.log" 2>/dev/null || true
    tail -n 15 "$ROOT/matcher/stderr.log" 2>/dev/null || true
fi

"""Settings. Bank secrets come from the environment or the .env file, never from code.

.env lives in the project root and is not in version control.
Create it with: python -m app.manage make-env
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
# MATCHER_ENV_FILE: another settings file instead of .env (the local MySQL test uses local-test/.env,
# so the Oracle .env is never read there). Not set: .env as always.
ENV_FILE = Path(os.environ.get("MATCHER_ENV_FILE") or REPO_ROOT / ".env")

# Path segment in /webhooks/{bank} -> bank code used everywhere else
BANK_SLUGS = {"abl": "ABL", "mcb": "MCB", "ubl": "UBL", "hbl": "HBL", "js": "JS", "meezan": "MEEZAN", "bok": "BOK"}

TIMESTAMP_TOLERANCE_SECONDS = 300      # X-Timestamp older (or newer) than 5 minutes is rejected
MAX_BODY_BYTES = 64 * 1024
MIN_SECRET_LENGTH = 32


def load_env_file(path: Path = ENV_FILE) -> None:
    """Read KEY=VALUE lines into os.environ. Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class ConfigError(ValueError):
    """A setting in .env is missing or not valid."""


def account_key(account: str | None) -> str:
    """How account numbers are compared: digits only, leading zeros removed, so
    "0001-895272" and "1895272" are the same account. "" if there are no non-zero digits."""
    return "".join(ch for ch in (account or "") if ch.isdigit()).lstrip("0")


def bank_accounts() -> dict[tuple[str, str], int]:
    """BANK_ACCOUNTS: the company's collection accounts, (bank, account_key) -> the EBS
    REMIT_BANK_ACCT_USE_ID. Written as BANK:ACCOUNT_NUMBER:USE_ID, comma separated, e.g.
    BANK_ACCOUNTS=ABL:0123456789:11268,MCB:0987654321:11272
    A bank may have several accounts, each with its own use id.
    """
    raw = os.environ.get("BANK_ACCOUNTS", "").strip()
    if not raw:
        raise ConfigError("BANK_ACCOUNTS is empty in .env: list the company accounts as "
                          "BANK:ACCOUNT_NUMBER:REMIT_BANK_ACCT_USE_ID, comma separated")
    out: dict[tuple[str, str], int] = {}
    for item in raw.split(","):
        parts = [p.strip() for p in item.strip().split(":")]
        if len(parts) != 3:
            raise ConfigError(f"BANK_ACCOUNTS: {item.strip()!r} is not BANK:ACCOUNT_NUMBER:USE_ID")
        bank, acct, use_id = parts[0].upper(), account_key(parts[1]), parts[2]
        if bank not in BANK_SLUGS.values():
            raise ConfigError(f"BANK_ACCOUNTS: unknown bank {parts[0]!r}")
        if not acct:
            raise ConfigError(f"BANK_ACCOUNTS: {item.strip()!r} has no account number")
        if not use_id.isdigit():
            raise ConfigError(f"BANK_ACCOUNTS: use id {use_id!r} must be a number")
        if (bank, acct) in out:
            raise ConfigError(f"BANK_ACCOUNTS: {bank} {parts[1]} is listed twice (account numbers "
                              "are compared as digits without leading zeros)")
        if int(use_id) in out.values():
            raise ConfigError(f"BANK_ACCOUNTS: use id {use_id} is given to two accounts")
        out[(bank, acct)] = int(use_id)
    return out


def secret_env_name(bank: str) -> str:
    return f"BANK_SECRET_{bank}"


def bank_secret(bank: str) -> bytes | None:
    """The shared HMAC secret for a bank, or None if it isn't configured properly."""
    value = os.environ.get(secret_env_name(bank), "")
    if len(value) < MIN_SECRET_LENGTH:
        return None
    return value.encode("utf-8")


load_env_file()

"""Settings. Bank secrets come from the environment or the .env file, never from code.

.env lives in the project root and is not in version control.
Create it with: python -m app.manage make-env
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = REPO_ROOT / ".env"

# Path segment in /webhooks/{bank} -> bank code used everywhere else
BANK_SLUGS = {"abl": "ABL", "ubl": "UBL", "hbl": "HBL", "js": "JS", "meezan": "MEEZAN", "bok": "BOK"}

# The company's collection accounts: (bank, account number) -> account type.
# A statement for any other account is refused.
ACCOUNTS = {
    ("ABL", "1001001001"): "CD", ("ABL", "1001001002"): "PLS",
    ("UBL", "2002002001"): "CD", ("UBL", "2002002002"): "PLS",
    ("HBL", "3003003001"): "CD", ("HBL", "3003003002"): "PLS",
    ("JS", "4004004001"): "CD", ("JS", "4004004002"): "PLS",
    ("MEEZAN", "5005005001"): "CD", ("MEEZAN", "5005005002"): "PLS",
    ("BOK", "6006006001"): "CD", ("BOK", "6006006002"): "PLS",
}

STATEMENTS_DIR = REPO_ROOT / "statements"     # where the fake bank writes statement CSVs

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


def is_dev() -> bool:
    """True only when APP_ENV is exactly 'dev'. Unset or anything else = production.

    Checked on every request, so the Test Bank page can't be left switched on by accident.
    """
    return os.environ.get("APP_ENV", "").strip().lower() == "dev"


class ConfigError(ValueError):
    """A setting in .env is missing or not valid."""


BACKENDS = ("sqlite", "oracle")


def db_backend() -> str:
    """DB_BACKEND: 'sqlite' (default, the demo database) or 'oracle' (EBS TEST, shadow mode)."""
    value = os.environ.get("DB_BACKEND", "").strip().lower() or "sqlite"
    if value not in BACKENDS:
        raise ConfigError(f"DB_BACKEND must be sqlite or oracle, not {value!r}")
    return value


def company_accounts() -> dict[tuple[str, str], str]:
    """The company's collection accounts: (bank, account number) -> CD/PLS.

    COMPANY_ACCOUNTS in .env replaces the prototype list (needed for real EBS
    data), written as BANK:ACCOUNT:TYPE pairs separated by commas, e.g.
    COMPANY_ACCOUNTS=ABL:0123456789:CD,ABL:0123456790:PLS
    """
    raw = os.environ.get("COMPANY_ACCOUNTS", "").strip()
    if not raw:
        return dict(ACCOUNTS)
    out: dict[tuple[str, str], str] = {}
    for item in raw.split(","):
        parts = [p.strip() for p in item.strip().split(":")]
        if len(parts) != 3:
            raise ConfigError(f"COMPANY_ACCOUNTS: {item.strip()!r} is not BANK:ACCOUNT:TYPE")
        bank, acct, typ = parts[0].upper(), parts[1], parts[2].upper()
        if bank not in BANK_SLUGS.values():
            raise ConfigError(f"COMPANY_ACCOUNTS: unknown bank {bank!r}")
        if typ not in ("CD", "PLS"):
            raise ConfigError(f"COMPANY_ACCOUNTS: type must be CD or PLS, not {typ!r}")
        if not acct.isdigit():
            raise ConfigError(f"COMPANY_ACCOUNTS: account {acct!r} must be digits only")
        if (bank, acct) in out:
            raise ConfigError(f"COMPANY_ACCOUNTS: {bank} {acct} is listed twice")
        out[(bank, acct)] = typ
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

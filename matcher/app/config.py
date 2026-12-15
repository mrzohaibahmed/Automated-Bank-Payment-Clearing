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


def secret_env_name(bank: str) -> str:
    return f"BANK_SECRET_{bank}"


def bank_secret(bank: str) -> bytes | None:
    """The shared HMAC secret for a bank, or None if it isn't configured properly."""
    value = os.environ.get(secret_env_name(bank), "")
    if len(value) < MIN_SECRET_LENGTH:
        return None
    return value.encode("utf-8")


load_env_file()

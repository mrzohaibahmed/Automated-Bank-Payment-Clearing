"""Which database the matcher uses, from DB_BACKEND in .env.

  sqlite (default)  db.py: the demo database, real clearing of demo records
  oracle            db_oracle.py: EBS TEST, shadow mode (WOULD_CLEAR, EBS untouched)
"""

from types import ModuleType

from . import db
from .config import db_backend


def current() -> ModuleType:
    if db_backend() == "oracle":
        from . import db_oracle          # imported only when used
        return db_oracle
    return db

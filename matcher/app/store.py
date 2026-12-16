"""Which database the matcher uses, from DB_BACKEND (environment or .env):

  oracle  (default, also when DB_BACKEND is empty or missing)  Oracle EBS TEST, app/db.py, unchanged
  mysql   the hosted test environment only: app/db_mysql.py, its own MySQL database

`db` is the chosen module; both offer the same functions to webhooks.py and main.py.
ERRORS are that driver's errors (the database could not be reached: answered 503).
Anything else in DB_BACKEND stops the server.
"""

import os

from .config import ConfigError  # importing config loads .env first

BACKEND = (os.environ.get("DB_BACKEND", "").strip().lower() or "oracle")

if BACKEND == "oracle":
    import oracledb

    from . import db

    ERRORS: tuple[type[BaseException], ...] = (oracledb.Error,)
    LABEL = "Oracle EBS TEST"
elif BACKEND == "mysql":
    import pymysql

    from . import db_mysql as db  # noqa: F401  (re-exported)

    ERRORS = (pymysql.Error,)
    LABEL = "The MySQL test database"
else:
    raise ConfigError(f"DB_BACKEND must be oracle or mysql, not {BACKEND!r}")

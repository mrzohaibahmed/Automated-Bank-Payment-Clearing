"""Matcher service: POST /webhooks/{bank} and GET /health. Stateless.

On start it connects to Oracle and refuses to start (the server exits) if the
settings are wrong or ORA_DSN does not reach the TEST database ORA_TEST_DB_NAME
on the TEST server ORA_TEST_SERVER_HOST.
Logs go to the console and to a daily file LOG_DIR/matcher.log (default: logs/ in
the project folder, kept LOG_KEEP_DAYS days, default 90).
No API documentation pages (/docs, /redoc, /openapi.json) are served.
GET /demo (a demo page, see demo.py) exists only when DEMO_ENABLED=true; otherwise it is 404.

DB_BACKEND=mysql (the hosted test environment, see app/store.py and app/db_mysql.py): no Oracle
at all. It starts only if its own MySQL TEST database is reachable and marked TEST, the Oracle
demo page is replaced by the test page /test (testpage.py), and every answered webhook is also
written to that database's webhook_log table.
Under Passenger (passenger_wsgi.py) FastAPI's lifespan may not run, so it calls startup() itself.
"""

import logging
import os
from contextlib import asynccontextmanager
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from . import store, webhooks
from .config import REPO_ROOT

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
log = logging.getLogger("matcher")


def log_to_file() -> Path:
    """Add the daily log file (once). Rotates at midnight; old days are kept LOG_KEEP_DAYS."""
    folder = Path(os.environ.get("LOG_DIR") or REPO_ROOT / "logs")
    path = folder / "matcher.log"
    root = logging.getLogger()
    if not any(getattr(h, "baseFilename", None) == str(path.resolve()) for h in root.handlers):
        folder.mkdir(parents=True, exist_ok=True)
        keep = os.environ.get("LOG_KEEP_DAYS", "90")
        handler = TimedRotatingFileHandler(path, when="midnight", encoding="utf-8",
                                           backupCount=int(keep) if keep.isdigit() else 90)
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        root.addHandler(handler)
    return path


db = store.db


def startup() -> None:
    """Log file, then the database (or refuse: the exception is raised). Safe to call again."""
    log.info("Logging to %s", log_to_file())
    try:
        db.start()
    except Exception as exc:
        log.critical("REFUSING TO START: %s", exc)
        raise
    if store.BACKEND == "mysql":
        if db.record_decision not in webhooks.listeners:
            webhooks.listeners.append(db.record_decision)
    elif demo is not None and demo.enabled():
        log.warning("DEMO PAGE ENABLED at /demo (this computer only): it signs requests with the "
                    "bank secrets. Never enable DEMO_ENABLED on a production server.")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    startup()
    yield
    db.stop()


app = FastAPI(title="Payment Clearing Matcher", version="0.6.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(webhooks.router)
if store.BACKEND == "oracle":
    from . import demo
    app.include_router(demo.router)
else:
    demo = None  # the demo page reads Oracle: not part of the hosted test environment
    from . import testpage
    app.include_router(testpage.router)   # {prefix}/test: the MySQL test page


@app.get("/health")
def health() -> JSONResponse:
    """Up and connected to the TEST database (Oracle, or MySQL with DB_BACKEND=mysql):
    {"status": "ok"}, else 503. Nothing else is
    disclosed (it needs no signature); the details go to the log. For the database, server
    and mode, run: python -m app.manage check-oracle"""
    try:
        s = db.current_settings()
        with db.connection() as conn:
            db.check_test_database(conn, s)
        return JSONResponse({"status": "ok"})
    except Exception as exc:  # report, don't crash
        log.error("HEALTH CHECK FAILED: %s", exc)
        return JSONResponse(status_code=503, content={"status": "degraded"})

"""Matcher service: POST /webhooks/{bank} and GET /health. Stateless.

On start it connects to Oracle and refuses to start (the server exits) if the
settings are wrong or ORA_DSN does not reach the TEST database ORA_TEST_DB_NAME
on the TEST server ORA_TEST_SERVER_HOST.
Logs go to the console and to a daily file LOG_DIR/matcher.log (default: logs/ in
the project folder, kept LOG_KEEP_DAYS days, default 90).
No API documentation pages (/docs, /redoc, /openapi.json) are served.
GET /demo (a demo page, see demo.py) exists only when DEMO_ENABLED=true; otherwise it is 404.
"""

import logging
import os
from contextlib import asynccontextmanager
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from . import db, demo
from .config import REPO_ROOT
from .webhooks import router as webhook_router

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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("Logging to %s", log_to_file())
    try:
        db.start()
    except Exception as exc:
        log.critical("REFUSING TO START: %s", exc)
        raise
    if demo.enabled():
        log.warning("DEMO PAGE ENABLED at /demo (this computer only): it signs requests with the "
                    "bank secrets. Never enable DEMO_ENABLED on a production server.")
    yield
    db.stop()


app = FastAPI(title="Payment Clearing Matcher", version="0.6.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(webhook_router)
app.include_router(demo.router)


@app.get("/health")
def health() -> JSONResponse:
    """Up and connected to the TEST database: {"status": "ok"}, else 503. Nothing else is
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

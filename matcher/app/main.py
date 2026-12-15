"""Matcher service: POST /webhooks/{bank} and GET /health. Stateless.

On start it connects to Oracle and refuses to start (the server exits) if the
settings are wrong or ORA_DSN does not reach the TEST database ORA_TEST_DB_NAME.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from . import db
from .webhooks import router as webhook_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("matcher")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        db.start()
    except Exception as exc:
        log.critical("REFUSING TO START: %s", exc)
        raise
    yield
    db.stop()


app = FastAPI(title="Payment Clearing Matcher", version="0.5.0", lifespan=lifespan)
app.include_router(webhook_router)


@app.get("/health")
def health() -> JSONResponse:
    """Up, connected to the TEST database, and which mode."""
    try:
        s = db.current_settings()
        with db.connection() as conn:
            names = db.check_test_database(conn, s)
        return JSONResponse({"status": "ok", "database": names[0], "container": names[1],
                             "org_id": s.org_id, "mode": "WRITE" if s.allow_write else "SHADOW"})
    except Exception as exc:  # report, don't crash
        return JSONResponse(status_code=503, content={"status": "degraded", "error": str(exc)})

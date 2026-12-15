"""Matcher service: GET /health, POST /webhooks/{bank}, and the finance review page.

With DB_BACKEND=oracle (EBS TEST, shadow mode) only /health and the webhooks
run: the finance pages work on the SQLite demo database, so they are switched
off rather than showing data that isn't the Oracle data.
"""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import store
from .config import db_backend
from .web import router as web_router
from .webhooks import router as webhook_router

app = FastAPI(title="Payment Clearing Matcher", version="0.4.0")
app.include_router(webhook_router)
BACKEND = db_backend()            # fixed when the server starts
if BACKEND == "sqlite":
    app.include_router(web_router)
else:
    from . import db_oracle
    # ALLOW_EBS_WRITE=true without a clearing API: refuse to start rather than run in
    # shadow mode while .env says receipts are being cleared.
    db_oracle.check_write_mode()

    @app.get("/", response_class=HTMLResponse)
    def oracle_mode_home() -> str:
        mode = ("SHADOW mode: unique matches are recorded as WOULD_CLEAR; EBS is not changed."
                if db_oracle.shadow_mode() else
                "WRITE mode: unique matches are CLEARED in EBS TEST.")
        return ("<!DOCTYPE html><title>Payment Clearing (Oracle EBS TEST)</title>"
                "<h1>Oracle EBS TEST</h1><p>DB_BACKEND=oracle: this server receives bank "
                f"webhooks. {mode} The finance pages are off with this backend.</p>"
                "<p>Results: <code>python -m app.manage shadow-report</code></p>")
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

SECURITY_HEADERS = {
    # No scripts at all; styles only from our own /static; forms only post back to us
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/health")
def health() -> JSONResponse:
    """Service is up; also reports whether the database can be read."""
    try:
        db = store.current()
        conn = db.connect()
        try:
            count, total = db.remitted_summary(conn)
        finally:
            conn.close()
        return JSONResponse({
            "status": "ok",
            "database": "ok",
            "backend": BACKEND,
            "shadow_mode": db.shadow_mode(),
            "remitted_count": count,
            "remitted_total": str(total),  # string, so JSON never turns it into a float
        })
    except Exception as exc:  # report, don't crash
        return JSONResponse(status_code=503,
                            content={"status": "degraded", "database": "unreachable",
                                     "backend": BACKEND, "error": str(exc)})

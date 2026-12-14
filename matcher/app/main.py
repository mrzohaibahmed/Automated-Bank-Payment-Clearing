"""Matcher service: GET /health, POST /webhooks/{bank}, and the finance review page."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db
from .web import router as web_router
from .webhooks import router as webhook_router

app = FastAPI(title="Payment Clearing Matcher", version="0.4.0")
app.include_router(webhook_router)
app.include_router(web_router)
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
        conn = db.connect()
        try:
            count, total = db.remitted_summary(conn)
        finally:
            conn.close()
        return JSONResponse({
            "status": "ok",
            "database": "ok",
            "remitted_count": count,
            "remitted_total": str(total),  # string, so JSON never turns it into a float
        })
    except Exception as exc:  # report, don't crash
        return JSONResponse(status_code=503,
                            content={"status": "degraded", "database": "unreachable",
                                     "error": str(exc)})

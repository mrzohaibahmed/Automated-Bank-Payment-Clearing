"""Entry point for cPanel "Setup Python App" (Passenger, WSGI): the hosted TEST environment ONLY.

Application root = this folder (it holds app/). Settings come from ../.env (written by
`python -m app.manage_mysql make-env`) or the app's environment variables, and must say
DB_BACKEND=mysql: this file refuses to load otherwise, so a hosted copy can never use Oracle.
Served at https://rhombus.global/collections (Application URL path "collections"):
  GET  /collections/health
  POST /collections/webhooks/{bank}

FastAPI is ASGI; a2wsgi adapts it to WSGI. Passenger may not run FastAPI's lifespan, so the start-up
(log file + database check, app.main.startup) runs here. If it fails (e.g. MySQL unreachable),
every request gets 503 and it is tried again after RETRY_SECONDS.

LiteSpeed/Passenger can import this file once and then fork worker processes; a2wsgi's event-loop
thread does not survive a fork, so each process makes its own adapter on its first request
(the same fix as the help desk app on this server).
"""

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from app import config  # noqa: E402,F401  (loads ../.env)

if os.environ.get("DB_BACKEND", "").strip().lower() != "mysql":
    raise RuntimeError("passenger_wsgi.py is for the hosted MySQL test environment only: set "
                       "DB_BACKEND=mysql (python -m app.manage_mysql make-env). Not started.")

from a2wsgi import ASGIMiddleware  # noqa: E402

from app import main  # noqa: E402

URL_PREFIX = "/collections"
RETRY_SECONDS = 30
log = logging.getLogger("matcher.passenger")

_lock = threading.Lock()
_started = False
_failed_at: float | None = None


def _ready() -> bool:
    """True once app.main.startup() has succeeded in this process; on failure retried later."""
    global _started, _failed_at
    if _started:
        return True
    with _lock:
        if _started:
            return True
        if _failed_at is not None and time.monotonic() - _failed_at < RETRY_SECONDS:
            return False
        try:
            main.startup()
            _started, _failed_at = True, None
        except Exception as exc:  # noqa: BLE001  (already logged as REFUSING TO START)
            _failed_at = time.monotonic()
            print(f"[matcher] not started: {exc}", file=sys.stderr, flush=True)
        return _started


def _unavailable(start_response):  # type: ignore[no-untyped-def]
    body = json.dumps({"status": "unavailable",
                       "detail": "The test server could not start; nothing was decided. Retry later."}).encode()
    start_response("503 Service Unavailable", [("Content-Type", "application/json"),
                                               ("Content-Length", str(len(body))),
                                               ("Retry-After", str(RETRY_SECONDS))])
    return [body]


_adapter: ASGIMiddleware | None = None
_adapter_pid: int | None = None


def _get_adapter() -> ASGIMiddleware:
    global _adapter, _adapter_pid
    pid = os.getpid()
    if _adapter is None or _adapter_pid != pid:
        with _lock:
            if _adapter is None or _adapter_pid != pid:
                _adapter = ASGIMiddleware(main.app)  # type: ignore[arg-type]
                _adapter_pid = pid
    return _adapter


def application(environ, start_response):  # type: ignore[no-untyped-def]
    path = environ.get("PATH_INFO", "")
    if not environ.get("SCRIPT_NAME") and (path == URL_PREFIX or path.startswith(URL_PREFIX + "/")):
        environ["SCRIPT_NAME"] = URL_PREFIX
        environ["PATH_INFO"] = path[len(URL_PREFIX):] or "/"
    if not _ready():
        return _unavailable(start_response)
    return _get_adapter()(environ, start_response)


_ready()  # at import: a restart checks the database before the first request

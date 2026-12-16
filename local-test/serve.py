"""Local copy of the hosted TEST environment: http://127.0.0.1:8001/collections (this computer only).

Serves matcher/passenger_wsgi.py's `application`, the same entry point cPanel's Passenger uses, so the
URL prefix, the a2wsgi bridge and the start-up checks are tested exactly as on the server.
Settings: local-test/.env (made by local-test/setup.ps1): MySQL only, never the Oracle .env.
Started by start-local-test.bat; stop it with stop-local-test.bat or Ctrl+C.
"""

import os
import sys
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

HERE = Path(__file__).resolve().parent
MATCHER = HERE.parent / "matcher"
PORT = 8001

os.environ["MATCHER_ENV_FILE"] = str(HERE / ".env")
if not (HERE / ".env").exists():
    sys.exit("local-test/.env is missing: run local-test/setup.ps1 first.")
sys.path.insert(0, str(MATCHER))

import passenger_wsgi  # noqa: E402


class Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class Handler(WSGIRequestHandler):
    def log_message(self, format, *args):  # noqa: A002  (one short line per request)
        sys.stderr.write(f"{self.log_date_time_string()} {format % args}\n")


if __name__ == "__main__":
    print(f"Local test server: http://127.0.0.1:{PORT}/collections  (Ctrl+C to stop)", flush=True)
    with make_server("127.0.0.1", PORT, passenger_wsgi.application, server_class=Server,
                     handler_class=Handler) as httpd:
        httpd.serve_forever()

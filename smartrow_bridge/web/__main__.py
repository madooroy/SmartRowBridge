"""Optional web page for the bridge: what the screen shows, on any phone or tablet on your Wi-Fi.

    python -m smartrow_bridge.web            serve on SRB_WEB_PORT (8080), the smartrow-web service
    python -m smartrow_bridge.web --port 9000

Like the screen, it only reads the bridge's status file, so the bridge runs the same
with or without it. It serves, read-only: the page (index.html, next to this file),
its app manifest, icons and service worker; /status.json, the bridge's status file
plus its age in seconds as the Pi sees it (so a tablet whose clock differs from the
Pi's can still tell when the bridge has stopped); the saved session summaries,
/sessions.json (the list), /session/<id>.json (one) and /strokes/<id>.json (its strokes,
for the photo cards); /progress.json?weeks=N, their trends; /peloton/classes.json, the Peloton
row classes indexed by tools/peloton_plans.py (for the Classes page), when there is one; and
/update.json, the installed version and any newer one (update.py). Its one write: POST
/update/install, from this page only and never while rowing, which asks the updater to run.
Standard library only.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import socket
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import sessions
from .. import status as status_file
from . import update

log = logging.getLogger("smartrow_bridge.web")

HERE = Path(__file__).parent
PAGE = HERE / "index.html"
# Fixed files next to the page: route -> (file, content type). Nothing else is ever served.
FILES = {
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}
MANIFEST = {
    "name": "SmartRow coach",
    "short_name": "Row coach",
    "display": "standalone",
    "background_color": "#000000",
    "theme_color": "#000000",
    "start_url": "/",
    "scope": "/",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
    ],
}


# The Peloton class index (tools/peloton_plans.py index writes it; install.sh makes the folder).
PELOTON_INDEX = "/var/lib/smartrow-bridge/peloton/classes.json"


def _env(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def status_payload(path: str, now: float | None = None) -> dict:
    """The status file with "age_s" added, or a stand-in saying the bridge isn't writing it."""
    now = time.time() if now is None else now
    status = status_file.read(path)
    if status is None:
        return {"stage": None, "age_s": None}
    status["age_s"] = round(now - float(status.get("time", 0)), 1)
    return status


# The page's end-of-row buttons: the screen's Y (finish), B held (drill) and X held (discard).
SESSION_ACTIONS = {"/session/finish": "finish", "/session/drill": "drill", "/session/discard": "discard",
                   # the page's box for the row just saved: that row only, named by its id
                   "/session/saved-drill": "saved_drill", "/session/saved-discard": "saved_discard"}
SESSION_ID = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{4}([0-9]{2})?$")

def own_host(host: str) -> bool:
    """A Host this page is served as: an IP address, localhost, NAME.local, the Pi's own name, or one
    listed in SRB_WEB_HOSTS. Another name (a site that points its own name at the Pi, DNS rebinding)
    may not ask for anything."""
    name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
    name = name.strip("[]").lower().rstrip(".")
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    extra = {h.strip().lower() for h in os.environ.get("SRB_WEB_HOSTS", "").split(",") if h.strip()}
    return name in {"localhost", socket.gethostname().lower()} | extra or name.endswith(".local")


def make_handler(path: str, session_dir: str = sessions.DEFAULT_DIR, peloton_index: str | None = None,
                 request_file: str | None = None):
    request_file = request_file or status_file.WEB_REQUEST_PATH
    peloton_index = peloton_index or _env("SRB_PELOTON_INDEX", PELOTON_INDEX)

    class Handler(BaseHTTPRequestHandler):
        server_version = "smartrow-web"

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - http.server's naming
            route = self.path.split("?", 1)[0]
            if route in ("/", "/index.html"):
                self._send(HTTPStatus.OK, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif route == "/status.json":
                self._send(HTTPStatus.OK, json.dumps(status_payload(path)).encode(), "application/json")
            elif route == "/progress.json":
                query = self.path.split("?", 1)[1] if "?" in self.path else ""
                weeks = dict(kv.split("=", 1) for kv in query.split("&") if "=" in kv).get("weeks", "")
                weeks = int(weeks) if weeks.isdigit() and 0 < int(weeks) <= 520 else None
                self._send(HTTPStatus.OK, json.dumps(sessions.progress(session_dir, weeks)).encode(),
                           "application/json")
            elif route == "/sessions.json":
                self._send(HTTPStatus.OK, json.dumps(sessions.list_sessions(session_dir)).encode(),
                           "application/json")
            elif route.startswith("/strokes/") and route.endswith(".json"):  # a session's strokes (photo cards)
                strokes = sessions.read_strokes(session_dir, route[len("/strokes/"):-len(".json")])
                if strokes is None:
                    self._send(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
                else:
                    self._send(HTTPStatus.OK, json.dumps(strokes).encode(), "application/json")
            elif route.startswith("/session/") and route.endswith(".json"):
                record = sessions.read_session(session_dir, route[len("/session/"):-len(".json")])
                if record is None:
                    self._send(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
                else:
                    self._send(HTTPStatus.OK, json.dumps(record).encode(), "application/json")
            elif route == "/peloton/sync.json":  # beside the index: when it was last updated (auto)
                try:
                    body = Path(peloton_index).with_name("sync.json").read_bytes()
                except OSError:
                    self._send(HTTPStatus.NOT_FOUND, b"No sync record\n", "text/plain; charset=utf-8")
                else:
                    self._send(HTTPStatus.OK, body, "application/json")
            elif route == "/peloton/classes.json":
                try:
                    body = Path(peloton_index).read_bytes()
                except OSError:
                    self._send(HTTPStatus.NOT_FOUND, b"No class index yet\n", "text/plain; charset=utf-8")
                else:
                    self._send(HTTPStatus.OK, body, "application/json")
            elif route in FILES:
                name, content_type = FILES[route]
                self._send(HTTPStatus.OK, (HERE / name).read_bytes(), content_type)
            elif route == "/update.json":  # the page asks once when opened, then while an update runs
                query = self.path.split("?", 1)[1] if "?" in self.path else ""
                version = update.installed()
                body = {"installed": version, "progress": update.progress(),
                        "rowing": update.rowing(status_payload(path))}
                if "check=1" in query.split("&"):
                    body["newer"] = update.newer(version)
                self._send(HTTPStatus.OK, json.dumps(body).encode(), "application/json")
            elif route == "/manifest.webmanifest":
                self._send(HTTPStatus.OK, json.dumps(MANIFEST).encode(), "application/manifest+json")
            else:
                self._send(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")

        do_HEAD = do_GET

        def do_POST(self) -> None:  # noqa: N802 - what the page can ask: install the update; end, mark or discard the row
            route, _, query = self.path.partition("?")
            if route not in ("/update/install", *SESSION_ACTIONS):
                self._send(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
                return
            # Only this page may ask: a browser sends Origin with a POST, and another site's differs.
            origin, host = self.headers.get("Origin", ""), self.headers.get("Host", "")
            if not host or origin.split("://", 1)[-1] != host:
                self._send(HTTPStatus.FORBIDDEN, b"Not from this page\n", "text/plain; charset=utf-8")
                return
            if not own_host(host):
                self._send(HTTPStatus.FORBIDDEN, b"Open the page by the Pi's IP address or NAME.local, "
                           b"or add this name to SRB_WEB_HOSTS\n", "text/plain; charset=utf-8")
                return
            if route in SESSION_ACTIONS:
                self._session_request(SESSION_ACTIONS[route], query)
                return
            if update.rowing(status_payload(path)):
                self._send(HTTPStatus.CONFLICT, b"Finish your row first\n", "text/plain; charset=utf-8")
                return
            running = update.progress()
            if running and running.get("state") == "running" and time.time() - running.get("time", 0) < 600:
                self._send(HTTPStatus.CONFLICT, b"Already updating\n", "text/plain; charset=utf-8")
                return
            try:
                update.request_install()
            except OSError as exc:
                log.warning("Update request not written: %s", exc)
                self._send(HTTPStatus.SERVICE_UNAVAILABLE,
                           b"Updater not set up: run install.sh once by hand\n", "text/plain; charset=utf-8")
                return
            self._send(HTTPStatus.ACCEPTED, b"Update started\n", "text/plain; charset=utf-8")

        def _session_request(self, action: str, query: str) -> None:
            """Done, Drills or Discard from the page, once the rower has stopped: left for the bridge as
            the screen's buttons leave them (status.request_path), the token returned for the page to
            follow it in the status (finish.token)."""
            st = status_payload(path)
            if not st or st.get("age_s") is None or st["age_s"] > 10:
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, b"The bridge isn't running\n", "text/plain; charset=utf-8")
                return
            if update.rowing(st):
                self._send(HTTPStatus.CONFLICT, b"Stop rowing first\n", "text/plain; charset=utf-8")
                return
            token = f"{time.time():.3f}"
            request = {"action": action, "token": token}
            if action == "drill":
                request["on"] = "on=0" not in query.split("&")
            if action.startswith("saved_"):
                session = urllib.parse.parse_qs(query).get("session", [""])[0]
                if not SESSION_ID.match(session):
                    self._send(HTTPStatus.BAD_REQUEST, b"Which row?\n", "text/plain; charset=utf-8")
                    return
                request["session"] = session
            try:
                status_file.write(request_file, request)
            except OSError as exc:
                log.warning("Request %s not written: %s", action, exc)
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, b"Couldn't reach the bridge\n", "text/plain; charset=utf-8")
                return
            self._send(HTTPStatus.ACCEPTED, json.dumps({"token": token}).encode(), "application/json")

        def log_message(self, fmt: str, *args) -> None:  # one request a second: keep the journal quiet
            log.debug("%s %s", self.address_string(), fmt % args)

    return Handler


def serve(port: int, path: str, host: str = "",
          session_dir: str = sessions.DEFAULT_DIR, request_file: str | None = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(path, session_dir, request_file=request_file))
    server.daemon_threads = True
    return server


def main() -> None:
    p = argparse.ArgumentParser(prog="smartrow-web", description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=int(_env("SRB_WEB_PORT", "8080")))
    p.add_argument("--status-file", default=_env("SRB_STATUS_FILE", status_file.DEFAULT_PATH))
    p.add_argument("--session-dir", default=_env("SRB_SESSION_DIR", sessions.DEFAULT_DIR))
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    server = serve(args.port, args.status_file, session_dir=args.session_dir)
    log.info("Web page on port %d; status file %s", args.port, args.status_file)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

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
/update.json, the installed version and any newer one (update.py). Its writes: POST
/update/install, from this page only and never while rowing, which asks the updater to run; the
end-of-row buttons; and Set up (setup.py: /setup/state.json, /setup/pin, /setup/signout; signed in
with the PIN: /setup.json, /setup/pin/change, /setup/action and /setup/result.json), whose changes the
root helper makes (setup_apply.py). Standard library only.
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
from . import setup, update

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
CHECKLIST_CACHE_S = 3.0
SETUP_ROUTES = ("/setup/pin", "/setup/signout", "/setup/pin/change", "/setup/action")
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
        _cache: tuple | None = None  # Set up's checklist, for CHECKLIST_CACHE_S (each open tab asks every 5 s)

        def _send(self, code: int, body: bytes, content_type: str, headers: dict | None = None) -> None:
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")  # never inside another site's page
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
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
            elif route == "/setup/state.json":
                self._json({"pin_set": setup.pin_set(), "signed_in": setup.signed_in(self.headers.get("Cookie")),
                            "wait_s": setup.wait_s()})
            elif route in ("/setup.json", "/setup/result.json"):
                if not setup.signed_in(self.headers.get("Cookie")):
                    self._json({"error": "Sign in with the PIN"}, HTTPStatus.UNAUTHORIZED)
                elif route == "/setup.json":
                    self._json(self._checklist())
                else:
                    rid = urllib.parse.parse_qs(self.path.partition("?")[2]).get("id", [""])[0]
                    answer = setup.result(rid) if re.fullmatch(r"[0-9a-f]{16}", rid) else None
                    if answer:
                        type(self)._cache = None
                    self._json(answer or {"waiting": True, "busy": setup.busy()})
            elif route == "/manifest.webmanifest":
                self._send(HTTPStatus.OK, json.dumps(MANIFEST).encode(), "application/manifest+json")
            else:
                self._send(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")

        do_HEAD = do_GET

        def do_POST(self) -> None:  # noqa: N802 - what the page can ask: install the update; end, mark or discard the row
            route, _, query = self.path.partition("?")
            if route not in ("/update/install", *SESSION_ACTIONS, *SETUP_ROUTES):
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
            if route in SETUP_ROUTES:
                try:
                    self._setup_post(route)
                except OSError as exc:  # no state folder: the service file is older than Set up
                    log.warning("Set up: %s", exc)
                    self._json({"ok": False, "message": "Set up needs the newer service files: update the Pi "
                                                        "(Update, or sudo bash install.sh)"}, HTTPStatus.SERVICE_UNAVAILABLE)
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

        def _json(self, body: dict, code: int = HTTPStatus.OK, headers: dict | None = None) -> None:
            self._send(code, json.dumps(body).encode(), "application/json", headers)

        def _body(self) -> dict | None:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if n <= 0 or n > 8192:
                return None
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None
            return body if isinstance(body, dict) else None

        def _setup_post(self, route: str) -> None:
            """Set up's writes (already checked: from this page, by the Pi's own name)."""
            cookie = self.headers.get("Cookie")
            if route == "/setup/signout":
                setup.sign_out(cookie)
                self._json({"ok": True}, headers={"Set-Cookie": setup.clear_cookie_header()})
                return
            body = self._body()
            if body is None:
                self._json({"ok": False, "message": "Bad request"}, HTTPStatus.BAD_REQUEST)
                return
            if route == "/setup/pin":
                token, message = setup.sign_in(str(body.get("pin") or ""), new=body.get("new") is True)
                if token is None:
                    self._json({"ok": False, "message": message, "wait_s": setup.wait_s()}, HTTPStatus.FORBIDDEN)
                else:
                    self._json({"ok": True, "message": message}, headers={"Set-Cookie": setup.cookie_header(token)})
                return
            if not setup.signed_in(cookie):
                self._json({"ok": False, "message": "Sign in with the PIN"}, HTTPStatus.UNAUTHORIZED)
                return
            if route == "/setup/pin/change":
                token, message = setup.change_pin(str(body.get("old") or ""), str(body.get("pin") or ""))
                if token is None:
                    self._json({"ok": False, "message": message}, HTTPStatus.BAD_REQUEST)
                else:
                    self._json({"ok": True, "message": message}, headers={"Set-Cookie": setup.cookie_header(token)})
                return
            request = setup.clean_request(body)
            if request is None:
                self._json({"ok": False, "message": "Unknown request"}, HTTPStatus.BAD_REQUEST)
                return
            if setup.busy() or setup.too_soon():
                self._json({"ok": False, "message": "Still working on the last one: try again in a moment"},
                           HTTPStatus.CONFLICT)
                return
            try:
                rid = setup.hand_over(request)
            except OSError as exc:
                log.warning("Set up request not written: %s", exc)
                self._json({"ok": False, "message": "Set up isn't installed on the Pi yet: run "
                                                    "sudo bash tools/setup_web.sh once"}, HTTPStatus.SERVICE_UNAVAILABLE)
                return
            self._json({"ok": True, "id": rid}, HTTPStatus.ACCEPTED)

        def _checklist(self) -> dict:
            """Set up's checklist: the bridge's own view (status "setup"), the Pi, and what is installed."""
            now = time.time()
            setup.busy()  # (deletes a request the helper never took: it may hold a key)
            if self._cache and now - self._cache[0] < CHECKLIST_CACHE_S:
                return self._cache[1]
            st = status_payload(path)
            live = st.get("age_s") is not None and st["age_s"] <= 10
            last_upload = None
            newest = sorted((p.stem for p in Path(session_dir).glob("*.json") if SESSION_ID.match(p.stem)), reverse=True)
            for sid in newest[:10]:
                record = sessions.read_session(session_dir, sid) or {}
                for dest, mark in (record.get("uploads") or {}).items():
                    if isinstance(mark, dict) and mark.get("sent_at") and not mark.get("failed"):
                        if last_upload is None or mark["sent_at"] > last_upload["at"]:
                            last_upload = {"at": mark["sent_at"], "to": dest}
                if last_upload:
                    break
            version = update.installed() or {}
            saved = dict(st.get("setup") or {}) if live else None
            known = setup.known_state()  # what the helper just saved: newer than the bridge's 10 s look
            if known and (saved is None or known.get("time", 0) > now - 30):
                saved = {**(saved or {}), "intervals": bool(known.get("intervals")), "strava": bool(known.get("strava"))}
            out = {
                "bridge": {"running": live, "stage": st.get("stage"), "pulley": st.get("pulley"),
                           "smartrow_app": st.get("smartrow_app"), "fitness_app": st.get("fitness_app"),
                           "fitness_name": st.get("fitness_name"), "heart_rate": st.get("heart_rate")},
                "setup": saved,
                "pi": setup.health(session_dir),
                "display": {"installed": setup.service_installed("smartrow-display.service"),
                            "running": setup.service_active("smartrow-display.service")},
                "peloton_classes": Path(peloton_index).exists(),
                "setup_helper": setup.service_installed("smartrow-setup.path"),
                "last_upload": last_upload,
                "version": version.get("commit") if isinstance(version, dict) else None,
            }
            type(self)._cache = (now, out)
            return out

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

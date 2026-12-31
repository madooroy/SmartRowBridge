# SPDX-License-Identifier: GPL-3.0-only
"""The root side of the web page's Set up: takes one request the page left, does it, answers.

    python -m smartrow_bridge.setup_apply      (smartrow-setup.service, started by smartrow-setup.path)

The web page runs as its own unprivileged user and can't write /etc/smartrow-bridge. It leaves a
request in /run/smartrow-bridge-web/setup-request.json (web/setup.py; readable by that user and root
only); this reads it, deletes it at once, does what it asks, and writes setup-result.json beside it:
{"id", "ok", "message", and for strava_start "url"}. Never a key or secret in the answer or the log.

Actions: intervals_set (key: checked with intervals.icu, saved only if it works), intervals_test,
intervals_remove; strava_start (client_id, client_secret: kept in a root-only pending file; answers
the sign-in link), strava_finish (url: the address the browser landed on after Authorize), strava_test,
strava_remove. A new intervals.icu key restarts the bridge (it reads the FTP at start) unless a row is
under way; then the FTP comes at the next start.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import intervals, strava
from . import status as status_file

log = logging.getLogger("smartrow_bridge.setup")

REQUEST_DIR = os.environ.get("SRB_SETUP_DIR", "/run/smartrow-bridge-web")
REQUEST_FILE, RESULT_FILE = "setup-request.json", "setup-result.json"
PENDING_FILE = "/etc/smartrow-bridge/strava.pending.json"
MAX_BYTES = 16384
MAX_AGE_S = 120  # an older request is thrown away (the page has given up on it)

KNOWN_ACTIONS = {"intervals_set", "intervals_test", "intervals_remove",
                 "strava_start", "strava_finish", "strava_test", "strava_remove"}
KEY_RE = re.compile(r"^[A-Za-z0-9]{10,100}$")
CLIENT_ID_RE = re.compile(r"^[0-9]{1,12}$")
SECRET_RE = re.compile(r"^[0-9a-fA-F]{20,80}$")


def take(directory: str | None = None) -> dict | None:
    """The request, read without following links, then deleted. None if absent, odd or too old."""
    path = os.path.join(directory or REQUEST_DIR, REQUEST_FILE)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        if os.path.islink(path):
            os.unlink(path)  # a link is never a request: gone, so the path unit doesn't fire again
        return None
    try:
        st = os.fstat(fd)
        data = os.read(fd, MAX_BYTES + 1) if stat.S_ISREG(st.st_mode) and st.st_size <= MAX_BYTES else b""
    finally:
        os.close(fd)
        try:
            os.unlink(path)
        except IsADirectoryError:
            import shutil
            shutil.rmtree(path, ignore_errors=True)  # never a request; gone, or the path unit fires forever
        except OSError:
            if os.path.isdir(path):
                import shutil
                shutil.rmtree(path, ignore_errors=True)
    try:
        request = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(request, dict) or not isinstance(request.get("id"), str):
        return None
    if not re.fullmatch(r"[0-9a-f]{16}", request["id"]):
        return None
    if not isinstance(request.get("time"), (int, float)) or abs(time.time() - request["time"]) > MAX_AGE_S:
        return None
    return request


def answer(rid: str, ok: bool, message: str, directory: str | None = None, **more) -> None:
    target = Path(directory or REQUEST_DIR) / RESULT_FILE
    tmp = target.with_name(f".{RESULT_FILE}.tmp")
    try:
        tmp.unlink()
    except OSError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"id": rid, "ok": ok, "message": message, "time": time.time(), **more}, f)
    os.replace(tmp, target)


def _save_text(path: str, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, target)


def _rowing(status_path: str) -> bool:
    """A row is under way, or just stopped and not yet saved: don't restart the bridge."""
    st = status_file.read(status_path) or {}
    if not st or time.time() - float(st.get("time", 0)) > 30:
        return False  # the bridge isn't writing its status: nothing to interrupt
    coach = st.get("coach") or {}
    return bool(st.get("rowing")) or bool(coach.get("session_strokes")) and not st.get("saved")


def _restart_bridge(status_path: str) -> str:
    if _rowing(status_path):
        return " The FTP and heart-rate zones come at the bridge's next start (a row is under way)."
    try:
        subprocess.run(["systemctl", "try-restart", "smartrow-bridge.service"], timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Bridge not restarted: %s", exc)
        return " Restart the bridge to read the FTP."
    return " The bridge restarted to read the FTP and heart-rate zones."


def do(request: dict, key_file: str, strava_file: str, status_path: str, pending_file: str | None = None) -> dict:
    pending_file = pending_file or PENDING_FILE
    """(ok, message, more) for one request, as a dict for answer()."""
    action = request.get("action")
    if action == "intervals_set":
        key = re.sub(r"\s+", "", str(request.get("key") or ""))
        if not KEY_RE.match(key):
            return {"ok": False, "message": "That doesn't look like an intervals.icu API key (Settings, Developer settings)."}
        try:
            name = intervals.athlete_name(key)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": "Not saved: " + intervals.describe_error(exc)}
        _save_text(key_file, key + "\n")
        log.info("intervals.icu key saved from the web page")
        return {"ok": True, "message": f"Connected as {name}." + _restart_bridge(status_path)}
    if action == "intervals_test":
        key = intervals.read_key(key_file)
        if not key:
            return {"ok": False, "message": "Not connected."}
        try:
            return {"ok": True, "message": f"Connected as {intervals.athlete_name(key)}."}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": intervals.describe_error(exc)}
    if action == "intervals_remove":
        Path(key_file).unlink(missing_ok=True)
        log.info("intervals.icu key removed from the web page")
        return {"ok": True, "message": "Removed: nothing more goes to intervals.icu."}
    if action == "strava_start":
        cid, secret = str(request.get("client_id") or ""), str(request.get("client_secret") or "")
        if not CLIENT_ID_RE.match(cid) or not SECRET_RE.match(secret):
            return {"ok": False, "message": "Check the Client ID (digits) and Client Secret (letters a-f and digits) "
                                            "on strava.com/settings/api."}
        _save_text(pending_file, json.dumps({"client_id": cid, "client_secret": secret, "time": time.time()}))
        return {"ok": True, "message": "Now sign in with Strava, tick both boxes and press Authorize.",
                "url": strava.authorize_url(cid)}
    if action == "strava_finish":
        try:
            pending = json.loads(Path(pending_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pending = None
        if not pending or time.time() - float(pending.get("time", 0)) > 3600:
            return {"ok": False, "message": "Start again: enter the Client ID and Secret, then sign in."}
        code, scope = strava.code_from(str(request.get("url") or ""))
        if not code or not re.fullmatch(r"[0-9A-Za-z]{10,100}", code):
            return {"ok": False, "message": "No code in that address: paste the whole address the browser landed on."}
        if scope and "activity:write" not in scope:
            return {"ok": False, "message": 'Strava gave no permission to upload: sign in again and tick "Upload your activities".'}
        try:
            got = strava.exchange_code(pending["client_id"], pending["client_secret"], code)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": strava.describe_error(exc)}
        strava._save(strava_file, {"client_id": pending["client_id"], "client_secret": pending["client_secret"],
                                   "access_token": got["access_token"], "refresh_token": got["refresh_token"],
                                   "expires_at": got["expires_at"], "since": time.time()})
        Path(pending_file).unlink(missing_ok=True)
        athlete = got.get("athlete") or {}
        who = " ".join(x for x in (athlete.get("firstname"), athlete.get("lastname")) if x)
        note = "" if not scope or "activity:read_all" in scope else \
            ' Without "View data about your private activities" the type and description can\'t be set after an upload.'
        log.info("Strava connected from the web page")
        return {"ok": True, "message": f"Connected{f' as {who}' if who else ''}. Now turn off the SmartRow app's "
                                       "own Strava link, or rows arrive twice." + note}
    if action == "strava_test":
        account = strava.StravaAccount(strava_file)
        if not account.configured:
            return {"ok": False, "message": "Not connected."}
        try:
            return {"ok": True, "message": f"Connected as {account.athlete_name()}."}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": strava.describe_error(exc)}
    if action == "strava_remove":
        Path(strava_file).unlink(missing_ok=True)
        Path(pending_file).unlink(missing_ok=True)
        log.info("Strava authorization removed from the web page")
        return {"ok": True, "message": "Removed: nothing more goes to Strava. (Revoke it on Strava too, under "
                                       "Settings, My Apps, if you like.)"}
    return {"ok": False, "message": "Unknown request."}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(name)s: %(message)s")
    request = take()
    if request is None:
        return 0
    env = os.environ.get
    key_file = env("SRB_INTERVALS_KEY_FILE", "").strip() or intervals.DEFAULT_KEY_FILE
    strava_file = env("SRB_STRAVA_FILE", "").strip() or strava.DEFAULT_FILE
    try:
        out = do(request, key_file=key_file, strava_file=strava_file,
                 status_path=env("SRB_STATUS_FILE", "").strip() or status_file.DEFAULT_PATH)
    except Exception:  # noqa: BLE001 - always an answer, so the page doesn't wait in vain (no secrets in it)
        action = request.get("action")
        log.exception("Set up request %s failed", action if action in KNOWN_ACTIONS else "(unknown)")
        out = {"ok": False, "message": "That didn't work (an error on the Pi: journalctl -u smartrow-setup)."}
    ok, message = out.pop("ok"), out.pop("message")
    write_state(key_file, strava_file)  # first: the page reads the state as soon as it sees the answer
    answer(request["id"], ok, message, **out)
    return 0


def write_state(key_file: str, strava_file: str, directory: str | None = None) -> None:
    """What is saved now, for the page (booleans only): it shows a change before the bridge notices."""
    target = Path(directory or REQUEST_DIR) / "setup-state.json"
    tmp = target.with_name(".setup-state.json.tmp")
    try:
        tmp.unlink()
    except OSError:
        pass
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"intervals": bool(intervals.read_key(key_file)),
                       "strava": strava.StravaAccount(strava_file).configured, "time": time.time()}, f)
        os.replace(tmp, target)
    except OSError as exc:
        log.warning("Set up state not written: %s", exc)


if __name__ == "__main__":
    sys.exit(main())

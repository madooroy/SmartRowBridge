# SPDX-License-Identifier: GPL-3.0-only
"""The web page's Set up: a PIN per device, the checklist, and the requests that change settings.

- PIN: 6 to 12 digits, chosen on the first visit to Set up. Each device enters it once and then stays
  signed in for SIGNED_IN_DAYS after it last used Set up (a cookie holding a random token; only the
  token's hash is kept). Rowing, the live page and the apps never ask for it. Wrong PINs: after
  FREE_TRIES, a wait that doubles each time (MIN_WAIT_S to MAX_WAIT_S), for every device at once.
  Forgotten: `sudo bash tools/reset_pin.sh` on the Pi deletes the PIN and every sign-in.
- Keys and secrets never stay with the page: a request is handed to the root helper (setup_apply.py)
  in a file only this service and root can read, which the helper deletes as it reads it; the page
  gets back only "connected", a name and messages. Nothing the page shows ever includes a key.
- The page's own state (PIN hash, sign-ins) lives in STATE_DIR, the service's systemd StateDirectory.

Standard library only (the web service has no extra packages).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

STATE_DIR = os.environ.get("STATE_DIRECTORY", "").split(":")[0] or os.environ.get(
    "SRB_WEB_STATE", "/var/lib/smartrow-bridge-web")
REQUEST_DIR = os.environ.get("SRB_SETUP_DIR", "/run/smartrow-bridge-web")
REQUEST_FILE = "setup-request.json"  # the root helper's path unit watches for it

COOKIE = "srb_setup"
SIGNED_IN_DAYS = 180
PIN_RE = re.compile(r"^[0-9]{6,12}$")
ITERATIONS = 200_000  # PBKDF2-SHA256: about a quarter of a second on a Pi 4
FREE_TRIES = 5
MIN_WAIT_S, MAX_WAIT_S = 30, 900
TOUCH_EVERY_S = 86400  # a sign-in's last use is saved at most once a day

ACTIONS = {"intervals_set", "intervals_remove", "intervals_test",
           "strava_start", "strava_finish", "strava_test", "strava_remove"}
MAX_FIELD = 2048

STALE_REQUEST_S = 120  # a request the helper never took (not installed, failed) is deleted after this
ACTION_GAP_S = 2.0  # at most one Set up request this often

_lock = threading.Lock()
_fails = {"n": 0, "until": 0.0}  # wrong PINs in a row (all devices), and the wait they set; kept in fails.json
_fails_loaded = [False]
_last_action = [0.0]


def _path(name: str) -> Path:
    return Path(STATE_DIR) / name


def _read(name: str) -> dict:
    try:
        data = json.loads(_path(name).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(name: str, data: dict) -> None:
    target = _path(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, target)


def _hash_pin(pin: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, ITERATIONS).hex()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def pin_set() -> bool:
    return bool(_read("pin.json").get("hash"))


def _load_fails() -> None:
    if not _fails_loaded[0]:
        saved = _read("fails.json")
        if isinstance(saved.get("n"), int) and isinstance(saved.get("until"), (int, float)):
            _fails.update(n=saved["n"], until=float(saved["until"]))
        _fails_loaded[0] = True


def _save_fails() -> None:
    try:
        _write("fails.json", dict(_fails))
    except OSError:
        pass


def wait_s(now: float | None = None) -> int:
    """Seconds before another PIN may be tried (0: now). Kept across restarts of the page."""
    now = time.time() if now is None else now
    _load_fails()
    return max(0, min(MAX_WAIT_S, round(_fails["until"] - now)))  # (a clock that jumped: never longer)


def _wrong(now: float) -> None:
    _fails["n"] += 1
    if _fails["n"] >= FREE_TRIES:
        _fails["until"] = now + min(MAX_WAIT_S, MIN_WAIT_S * 2 ** (_fails["n"] - FREE_TRIES))
    _save_fails()


def _check(pin: str, stored: dict) -> bool:
    try:
        salt = bytes.fromhex(stored.get("salt", ""))
    except ValueError:
        return False
    return hmac.compare_digest(_hash_pin(pin, salt), stored.get("hash", ""))


def _new_token(now: float) -> str:
    token = secrets.token_urlsafe(32)
    tokens = _read("tokens.json")
    tokens = {h: t for h, t in tokens.items() if isinstance(t, (int, float)) and now - t < SIGNED_IN_DAYS * 86400}
    tokens[_token_hash(token)] = now
    _write("tokens.json", tokens)
    return token


def sign_in(pin: str, new: bool = False, now: float | None = None) -> tuple[str | None, str]:
    """(token, message). new: the first visit choosing the PIN (only while none is set); else the PIN is
    checked. None and why when refused."""
    now = time.time() if now is None else now
    with _lock:
        if not PIN_RE.match(pin or ""):
            return None, "The PIN is 6 to 12 digits."
        stored = _read("pin.json")
        if not stored.get("hash"):
            if not new:
                return None, "No PIN yet: choose one."
            salt = secrets.token_bytes(16)
            _write("pin.json", {"salt": salt.hex(), "hash": _hash_pin(pin, salt), "set_at": now})
            _fails.update(n=0, until=0.0)
            _save_fails()
            return _new_token(now), "PIN set."
        if new:
            return None, "A PIN is already set here: enter it."
        if wait_s(now):
            return None, f"Too many wrong PINs: try again in {wait_s(now)} s."
        if not _check(pin, stored):
            _wrong(now)
            return None, "Wrong PIN." + (f" Wait {wait_s(now)} s." if wait_s(now) else "")
        _fails.update(n=0, until=0.0)
        _save_fails()
        return _new_token(now), "Signed in."


def signed_in(cookie_header: str | None, now: float | None = None) -> bool:
    """Whether the request's cookie is a current sign-in (and note its use, at most daily)."""
    now = time.time() if now is None else now
    token = _cookie(cookie_header)
    if not token or not pin_set():
        return False
    with _lock:
        tokens = _read("tokens.json")
        h = _token_hash(token)
        last = tokens.get(h)
        if not isinstance(last, (int, float)) or now - last > SIGNED_IN_DAYS * 86400:
            return False
        if now - last > TOUCH_EVERY_S:
            tokens[h] = now
            _write("tokens.json", tokens)
        return True


def sign_out(cookie_header: str | None) -> None:
    token = _cookie(cookie_header)
    if not token:
        return
    with _lock:
        tokens = _read("tokens.json")
        if tokens.pop(_token_hash(token), None) is not None:
            _write("tokens.json", tokens)


def change_pin(old_pin: str, new_pin: str, now: float | None = None) -> tuple[str | None, str]:
    """A new PIN (from a signed-in device, with the current PIN): every other device signs in again."""
    now = time.time() if now is None else now
    if not PIN_RE.match(new_pin or ""):
        return None, "The PIN is 6 to 12 digits."
    with _lock:
        if wait_s(now):
            return None, f"Too many wrong PINs: try again in {wait_s(now)} s."
        if not _check(old_pin or "", _read("pin.json")):
            _wrong(now)
            return None, "The current PIN is wrong."
        _fails.update(n=0, until=0.0)
        _save_fails()
        salt = secrets.token_bytes(16)
        _write("pin.json", {"salt": salt.hex(), "hash": _hash_pin(new_pin, salt), "set_at": now})
        _write("tokens.json", {})
        return _new_token(now), "PIN changed; other devices sign in again."


def _cookie(header: str | None) -> str | None:
    for part in (header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE and re.fullmatch(r"[A-Za-z0-9_-]{20,100}", value or ""):
            return value
    return None


def cookie_header(token: str) -> str:
    return f"{COOKIE}={token}; Max-Age={SIGNED_IN_DAYS * 86400}; Path=/; HttpOnly; SameSite=Strict"


def clear_cookie_header() -> str:
    return f"{COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"


# ------------------------------------------------------------------ requests for the root helper

def clean_request(body: dict) -> dict | None:
    """The request as the helper will take it: a known action and short string fields only."""
    if not isinstance(body, dict) or body.get("action") not in ACTIONS:
        return None
    out = {"action": body["action"]}
    for k in ("key", "client_id", "client_secret", "url"):
        v = body.get(k)
        if v is None:
            continue
        if not isinstance(v, str) or len(v) > MAX_FIELD:
            return None
        out[k] = v.strip()
    return out


def hand_over(request: dict, directory: str | None = None) -> str:
    """Leave the request for the helper (readable by this service and root only); returns its id."""
    rid = secrets.token_hex(8)
    target = Path(directory or REQUEST_DIR) / REQUEST_FILE
    tmp = target.with_name(f".{REQUEST_FILE}.{rid}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({**request, "id": rid, "time": time.time()}, f)
    os.replace(tmp, target)
    return rid


def result(rid: str, directory: str | None = None) -> dict | None:
    """The helper's answer to request rid, or None while it works on it."""
    try:
        if not re.fullmatch(r"[0-9a-f]{16}", rid or ""):
            return None
        data = json.loads((Path(directory or REQUEST_DIR) / f"setup-result-{rid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("id") == rid else None


def busy(directory: str | None = None) -> bool:
    """A request is still waiting for the helper (one at a time). One it never took (the helper not
    installed, or failed) is deleted after STALE_REQUEST_S: it may hold a key."""
    p = Path(directory or REQUEST_DIR) / REQUEST_FILE
    try:
        age = time.time() - p.lstat().st_mtime
    except OSError:
        return False
    if age < STALE_REQUEST_S:
        return True
    try:
        p.unlink()
    except OSError:
        pass
    return False


def too_soon(now: float | None = None) -> bool:
    """At most one request every ACTION_GAP_S (the helper starts once per request)."""
    now = time.time() if now is None else now
    if now - _last_action[0] < ACTION_GAP_S:
        return True
    _last_action[0] = now
    return False


def known_state(directory: str | None = None) -> dict | None:
    """What the helper last saw saved ({"intervals", "strava", "time"}), newer than the bridge's view."""
    try:
        data = json.loads((Path(directory or REQUEST_DIR) / "setup-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ------------------------------------------------------------------ the Pi

def _read_text(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="ascii", errors="replace")
    except OSError:
        return None


def health(session_dir: str, now: float | None = None) -> dict:
    """The Pi's tile: temperature, Wi-Fi, SD card, up time. Each None when it can't be read."""
    out: dict = {"temp_c": None, "wifi": None, "disk_free_pct": None, "up_s": None}
    t = _read_text("/sys/class/thermal/thermal_zone0/temp")
    if t and t.strip().lstrip("-").isdigit():
        out["temp_c"] = round(int(t) / 1000)
    w = _read_text("/proc/net/wireless")
    if w:
        for line in w.splitlines()[2:]:  # "wlan0: 0000   58.  -52.  ..."
            parts = line.split()
            if len(parts) >= 4 and parts[0].endswith(":"):
                try:
                    dbm = float(parts[3].rstrip("."))
                except ValueError:
                    continue
                out["wifi"] = {"dbm": round(dbm), "level": "good" if dbm >= -65 else "fair" if dbm >= -75 else "weak"}
                break
    try:
        du = shutil.disk_usage(session_dir if Path(session_dir).exists() else "/")
        out["disk_free_pct"] = round(100 * du.free / du.total)
    except OSError:
        pass
    u = _read_text("/proc/uptime")
    if u:
        try:
            out["up_s"] = round(float(u.split()[0]))
        except (ValueError, IndexError):
            pass
    return out


def service_active(name: str) -> bool | None:
    """Whether a systemd service runs (None: can't tell). Read-only; any user may ask."""
    try:
        r = subprocess.run(["systemctl", "is-active", "--quiet", name], timeout=3, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.returncode == 0


def service_installed(name: str) -> bool:
    return Path("/etc/systemd/system", name).exists()

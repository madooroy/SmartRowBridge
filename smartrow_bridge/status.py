"""A small status file for anything that wants to show what the bridge is doing.

Once a second the bridge writes /run/smartrow-bridge/status.json (in RAM, so no SD
card wear). The optional screen (smartrow_bridge.display) reads it; the bridge does
not depend on anyone reading it, and a reader never talks to the bridge directly.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import time
from dataclasses import asdict

from .protocol import RowingMetrics

log = logging.getLogger(__name__)

DEFAULT_PATH = "/run/smartrow-bridge/status.json"
VERSION = 1

# Stages the bridge goes through after it starts.
STARTING = "starting"  # finding and preparing the two radios
SEARCHING = "searching"  # scanning for the pulley (it sleeps until the handle is pulled)
CONNECTED = "connected"  # pulley connected, virtual devices advertising
RECONNECTING = "reconnecting"  # pulley link lost, scanning again
RESTING = "resting"  # let go of after no rowing for a while (it switches itself off); a pull wakes it


def pulley_label(name: str, manufacturer_data: dict[int, bytes]) -> str:
    """The name the SmartRow app shows, e.g. "SmartRow-34" (the pulley ID is the manufacturer data)."""
    pulley_id = manufacturer_data.get(0x1235, b"")
    text = pulley_id.decode("ascii", "replace").strip("\x00 ") if pulley_id else ""
    return f"{name}-{text}" if text.isprintable() and text else name


def build(
    stage: str,
    pulley: str | None,
    smartrow_app: bool,
    fitness_app: bool,
    clone_name: str | None,
    fitness_name: str,
    metrics: RowingMetrics,
    rowing: bool,
    now: float | None = None,
    coach: dict | None = None,
    heart_rate: dict | None = None,
    uploads: dict | None = None,
    finish: dict | None = None,
    drill: bool = False,
    saved: dict | None = None,
    setup: dict | None = None,
) -> dict:
    m = asdict(metrics)
    for key in ("last_stroke_time", "stopped"):
        m.pop(key)
    return {
        "version": VERSION,
        "time": time.time() if now is None else now,
        "stage": stage,
        "pulley": pulley,
        "smartrow_app": smartrow_app,
        "fitness_app": fitness_app,
        "clone_name": clone_name,
        "fitness_name": fitness_name,
        "rowing": rowing,
        "metrics": m,
        "coach": coach,  # smartrow_bridge.coach.IntervalCoach.state(), or None when off
        "heart_rate": heart_rate,  # {"name", "connected"} of the bridge's strap, or None when off
        "uploads": uploads,  # smartrow_bridge.uploads.Uploader.snapshot(), or None without session saving
        "finish": finish,  # the last "Done" request handled: {"token", "session"} (see request_path)
        "drill": drill,  # this session is marked as drills (B held on the screen)
        "saved": saved,  # the row just saved: {"session", "how", "elapsed_s", "distance_m", "drill", "left_s"}
        "setup": setup,  # for the web page's Set up checklist (bridge._setup_status); never a key
    }


def write(path: str, status: dict) -> None:
    """Replace the file in one step, so a reader never sees half of it."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(status, f)
    os.replace(tmp, path)


def request_path(status_path: str) -> str:
    """Where the screen leaves a request for the bridge (button Y: "Done"), beside the status file."""
    return os.path.join(os.path.dirname(status_path) or ".", "request.json")


def film_path(status_path: str) -> str:
    """Film mode is on while this file exists (beside the status file): the screen's LED shows the
    pulley's drive flag, for lining a video up with the pulley (display/__main__.py)."""
    return os.path.join(os.path.dirname(status_path) or ".", "film")


def flag_path(status_path: str) -> str:
    """In film mode the bridge writes the drive flag here at each change: "1" (on) or "0" (off)."""
    return os.path.join(os.path.dirname(status_path) or ".", "flag")


def send_request(status_path: str, action: str) -> str:
    """Leave a request for the bridge; returns its token (echoed in the status when handled)."""
    token = f"{time.time():.3f}"
    write(request_path(status_path), {"action": action, "token": token})
    return token


# The web page's requests (Done, Drills, Discard): a file of its own, in the web service's own runtime
# directory (systemd RuntimeDirectory=, owned by its unprivileged user), as it can't write beside the
# status file; the bridge (root) takes them from there too.
WEB_REQUEST_PATH = os.environ.get("SRB_WEB_REQUEST_FILE", "/run/smartrow-bridge-web/request.json")


def take_request(status_path: str) -> dict | None:
    """The waiting request, if any (removed, so it is handled once)."""
    return take_file(request_path(status_path))


def take_file(path: str) -> dict | None:
    """A request file's request, if any (removed, so it is handled once). Only a regular file holding
    an object: the web page's file is in a folder another user owns (no FIFO to block on)."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            os.unlink(path)
            return None
    except OSError:
        return None
    request = read(path)
    try:
        os.unlink(path)  # handled once, or thrown away if it isn't a request
    except OSError:
        pass
    return request if isinstance(request, dict) else None


def read(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None

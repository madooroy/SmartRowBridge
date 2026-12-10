"""Updating the Pi from the web page: is there a newer version, and asking for it to be installed.

The web page stays unprivileged. It only:
  * reads /opt/smartrow-bridge/VERSION.json (written by install.sh: the commit installed, its branch
    and the GitHub repository it came from),
  * asks GitHub, once when the page is opened (cached for a few minutes), which commits are newer,
  * reads the updater's progress file, and
  * drops an empty request file that systemd's smartrow-update.path turns into a run of
    tools/update_pi.sh as root (pull, install.sh, check the bridge came back, else put the old one back).

Nothing is installed without a tap on "Install now", and never while you're rowing.
"""

from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path

VERSION_FILE = "/opt/smartrow-bridge/VERSION.json"
UPDATE_DIR = "/var/lib/smartrow-bridge/update"  # request file (from the page) and progress (from the updater)
CHECK_CACHE_S = 300  # opening the page again within 5 minutes reuses the last answer (GitHub's limit is 60/hour)

_cache: dict = {"key": None, "time": 0.0, "value": None}


def installed(path: str | None = None) -> dict | None:
    try:
        return json.loads(Path(path or VERSION_FILE).read_text())
    except (OSError, ValueError):
        return None


def github_repo(remote: str) -> str | None:
    """owner/name from a GitHub remote URL (https or ssh), else None."""
    m = re.search(r"github\.com[:/]+([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", remote or "")
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "smartrow-bridge-updater"})
    with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310 - fixed https URL
        return json.loads(r.read())


def newer(version: dict | None, fetch=_fetch_json, now: float | None = None) -> dict:
    """{"available": bool, "commits": [{"subject", "date"}], "error": str|None} for the installed version
    against its branch on GitHub."""
    now = time.time() if now is None else now
    if not version or not version.get("commit") or not version.get("branch"):
        return {"available": False, "commits": [], "error": "installed version unknown (run install.sh once)"}
    repo = github_repo(version.get("remote", ""))
    if not repo:
        return {"available": False, "commits": [], "error": "not installed from GitHub"}
    key = (repo, version["commit"], version["branch"])
    if _cache["key"] == key and now - _cache["time"] < CHECK_CACHE_S:
        return _cache["value"]
    try:
        data = fetch(f"https://api.github.com/repos/{repo}/compare/{version['commit']}...{version['branch']}")
        commits = [{"subject": c["commit"]["message"].splitlines()[0],
                    "date": c["commit"]["committer"]["date"]} for c in data.get("commits", [])]
        value = {"available": data.get("ahead_by", 0) > 0 and data.get("behind_by", 0) == 0,
                 "commits": commits[-20:], "count": data.get("ahead_by", 0), "error": None}
    except Exception as exc:  # noqa: BLE001 - offline, rate-limited: just no button
        value = {"available": False, "commits": [], "error": f"couldn't check GitHub ({exc.__class__.__name__})"}
    _cache.update(key=key, time=now, value=value)
    return value


def progress(directory: str | None = None) -> dict | None:
    """The updater's last progress record, if any."""
    try:
        return json.loads((Path(directory or UPDATE_DIR) / "status.json").read_text())
    except (OSError, ValueError):
        return None


def rowing(status: dict | None) -> bool:
    """True while rowing or within 30 s of the last stroke (by the bridge's own status file)."""
    if not status or status.get("age_s") is None or status["age_s"] > 10:
        return False  # bridge not writing: nothing to interrupt
    if status.get("rowing"):
        return True
    coach = status.get("coach")
    # The coach goes idle 30 s after the last stroke (coach.IDLE_S).
    return bool(coach) and coach.get("idle") is False


def request_install(directory: str | None = None) -> None:
    """Ask the updater to run (systemd watches for this file)."""
    Path(directory or UPDATE_DIR, "request").write_text(f"{time.time():.0f}\n")

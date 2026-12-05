#!/usr/bin/env python3
"""Give planned Peloton rows on the intervals.icu calendar the class's skyline.

A planned row whose description links a Peloton row class (members.onepeloton.com/...classId=...)
gets one step per stretch of the class's plan, as intervals.icu draws planned bike workouts: each
stretch's real length, Peloton's intensity band as a % of FTP (so the bars follow the FTP), no step
text. The rest of the description is kept. The plans come from the class list the Pi keeps
(tools/peloton_plans.py, its cache folder); a class not in it yet is left for the next run (the
weekly update adds new classes). The steps are for planning only: the bridge follows a planned
workout only from a FIT file put in its workout folder, never from the calendar.

    sudo python3 tools/peloton_calendar.py --cache peloton-cache            add skylines (next 8 weeks)
    sudo python3 tools/peloton_calendar.py --cache peloton-cache --dry-run  show what it would do

Run daily by smartrow-peloton-calendar.timer, as root (the intervals.icu key is readable by root only).
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from smartrow_bridge import webapi  # noqa: E402
from tools import peloton_plans  # noqa: E402

API = "https://intervals.icu/api/v1"
KEY_FILE = "/etc/smartrow-bridge/intervals.key"
DAYS_AHEAD = 56
CLASS_LINK = re.compile(r"onepeloton\.com/classes/rowing\S*?classId=([0-9a-f]{32})")
STEP_LINE = re.compile(r"^\s*-\s")  # a workout step line in an intervals.icu description
# Peloton's bands as % of FTP: the same edges as the coach's (coach.FTP_BOUNDS_PCT: 44/72/88/116).
BAND_PCT = {"Recovery": (30, 44), "Easy": (44, 72), "Moderate": (72, 88), "Challenging": (88, 116), "Max": (116, 140)}
ROW_TYPES = {"Rowing", "VirtualRow"}


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"API_KEY:{key}".encode()).decode()}


def _length(seconds: int) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}m{s}s" if m and s else f"{m}m" if m else f"{s}s"


def steps(stretches: list[tuple[int, int, str]]) -> list[str]:
    """intervals.icu workout lines for a class plan [(start s, length s, intensity)]: from the first
    target to the last; a stretch without a target between two (rare) as Recovery."""
    out, end = [], None
    for start, length, label in stretches:
        if label not in BAND_PCT:
            continue
        if end is not None and start - end >= 5:
            out.append(f"- {_length(start - end)} {BAND_PCT['Recovery'][0]}-{BAND_PCT['Recovery'][1]}%")
        lo, hi = BAND_PCT[label]
        out.append(f"- {_length(length)} {lo}-{hi}%")
        end = start + length
    return out


def has_targets(event: dict) -> bool:
    doc = event.get("workout_doc") or {}
    return any(s.get("power") for s in doc.get("steps") or [])


def new_description(description: str, lines: list[str]) -> str:
    """The description with its step lines (if any) replaced by the class's steps, at the end."""
    kept = [line for line in (description or "").splitlines() if not STEP_LINE.match(line)]
    while kept and not kept[-1].strip():
        kept.pop()
    while kept and not kept[0].strip():
        kept.pop(0)
    return "\n".join(kept + ([""] if kept else []) + lines) + "\n"


def class_plan(cache: Path, class_id: str) -> list[tuple[int, int, str]] | None:
    try:
        details = json.loads((cache / "classes" / f"{class_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return peloton_plans.plan(details, peloton_plans.PELOTON_LEVELS) or None


def run(key: str, cache: Path, today: date, dry_run: bool = False, request=webapi.request) -> list[str]:
    """Add the skylines; returns one line per planned Peloton row looked at."""
    params = f"?oldest={today.isoformat()}&newest={(today + timedelta(days=DAYS_AHEAD)).isoformat()}&category=WORKOUT"
    events = request("GET", f"{API}/athlete/0/events{params}", _auth(key))
    said = []
    for e in events or []:
        found = CLASS_LINK.search(e.get("description") or "")
        if not found or (e.get("type") and e["type"] not in ROW_TYPES):
            continue
        name = " ".join(x for x in ((e.get("start_date_local") or "")[:10], e.get("name") or "planned row") if x)
        if has_targets(e):
            said.append(f"{name}: has its skyline")
            continue
        stretches = class_plan(cache, found.group(1))
        if not stretches:
            said.append(f"{name}: class not in the Pi's list yet (next run)")
            continue
        lines = steps(stretches)
        if not dry_run:
            request("PUT", f"{API}/athlete/0/events/{e['id']}", _auth(key),
                    json_body={"description": new_description(e.get("description") or "", lines)})
        said.append(f"{name}: {'would add' if dry_run else 'added'} {len(lines)} steps")
    return said


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--cache", required=True, help="the class list's cache folder (tools/peloton_plans.py)")
    p.add_argument("--key-file", default=KEY_FILE)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    try:
        key = Path(args.key_file).read_text(encoding="utf-8").strip()
    except OSError:
        print(f"No intervals.icu key at {args.key_file}: nothing to do.")
        return 0
    for line in run(key, Path(args.cache), date.today(), args.dry_run):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())

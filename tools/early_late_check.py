#!/usr/bin/env python3
"""Run the early-vs-late check (coach.early_late) over saved sessions, to see what it would say.

Read-only: it prints one line per session and changes nothing. On the Pi:
    /opt/smartrow-bridge/venv/bin/python tools/early_late_check.py
or with a folder of saved sessions: python3 tools/early_late_check.py DIR
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from smartrow_bridge import coach  # noqa: E402

DIR = Path(sys.argv[1] if len(sys.argv) > 1 else "/var/lib/smartrow-bridge/sessions")


def log_rows(strokes: list[dict]) -> list[tuple]:
    return [(s.get("t") or 0, s.get("distance_m") or 0, s.get("power_w") or 0, s.get("spm") or 0,
             s.get("heart_rate") or 0, s.get("length_cm") or 0, tuple(s.get("force_n") or ()), None) + (0,) * 9
            for s in strokes]


for path in sorted(DIR.glob("*.strokes.json")):
    sid = path.name[: -len(".strokes.json")]
    try:
        data = json.loads(path.read_text())
        strokes = [dict(zip(data["columns"], r)) for r in data["rows"]] if isinstance(data, dict) else data
        summary = DIR / (sid + ".json")
        ref = json.loads(summary.read_text()).get("steady_power_w") if summary.exists() else None
        el = coach.early_late(log_rows(strokes), ref)
    except Exception as e:  # noqa: BLE001
        print(f"{sid}: error {e}")
        continue
    if not el:
        print(f"{sid}: no check (under 28 min of rowing, or too few strokes near Easy power at either end)")
        continue
    e, l, c = el["early"], el["late"], el["change"]
    hr = "" if c["hr_pct"] is None else "%+.0f%%" % c["hr_pct"]
    print("%s: %s %s push %+.0f%% rate %+.1f stall %s->%s%% hr/W %s (%.0f/%.0f W)" % (
        sid, el["verdict"] or "power not matched", el["faded"] or "", c["push_pct"], c["spm"],
        e["stall_pct"], l["stall_pct"], hr, e["power_w"], l["power_w"]))

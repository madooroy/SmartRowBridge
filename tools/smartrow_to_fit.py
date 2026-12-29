#!/usr/bin/env python3
"""Turn a SmartRow app CSV export into a FIT file for intervals.icu (or Strava, Garmin Connect...).

For a rower without the Pi: export the row from the SmartRow app (or smartrow.fit) as CSV, run this,
and upload the .fit it writes. It carries what the Pi's own uploads carry: one record per stroke
(time, distance, power, stroke rate, heart rate if recorded) and, as the Rowing Data Standard's
developer fields (RITA, v1.0-RC), the handle's travel, the stroke's work, its average and peak
force, where the peak lands and the force curve, plus drive and recovery times from a SmartRow
handle's export. The efforts the coach finds in the row become laps (intervals).

    python3 tools/smartrow_to_fit.py EXPORT.csv [--ftp 200] [--out row.fit]

On the Pi: /opt/smartrow-bridge/venv/bin/python tools/smartrow_to_fit.py EXPORT.csv
Elsewhere: Python 3.10+ with `pip install fit-tool`, run from this repository's folder.
"""

from __future__ import annotations

import argparse
import os
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from smartrow_bridge import coach, fitfile, sessions  # noqa: E402
from smartrow_bridge.coach import CoachSettings  # noqa: E402
from tools import coach_replay  # noqa: E402


def convert(csv_path: Path, out: Path, ftp: float | None = None) -> dict:
    """Write the FIT; returns a short summary {strokes, laps, distance_m, minutes}."""
    with tempfile.TemporaryDirectory() as tmp:
        try:  # as the bridge would
            coach.set_bounds(coach.parse_bounds(os.environ.get("SRB_COACH_BANDS", "")))
        except ValueError as exc:
            raise SystemExit(f"SRB_COACH_BANDS: {exc}") from None
        result = coach_replay.replay(csv_path, CoachSettings(), Path(tmp), ftp=ftp, rower="the rower")
        record = json.loads(result["saved"].read_text(encoding="utf-8"))
        strokes = sessions.read_strokes(tmp, record["id"]) or []
    if not strokes:
        raise SystemExit(f"{csv_path.name}: no strokes in it.")
    out.write_bytes(fitfile.build(record, strokes))
    return {"strokes": len(strokes), "laps": len(record.get("intervals") or []),
            "distance_m": record.get("distance_m"), "minutes": round((record.get("elapsed_s") or 0) / 60)}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("csv", type=Path, help="a SmartRow CSV export")
    p.add_argument("--ftp", type=float, help="rowing FTP in watts: efforts named by Peloton's bands (optional)")
    p.add_argument("--out", type=Path, help="the FIT file to write (default: next to the CSV, .fit)")
    args = p.parse_args(argv)
    out = args.out or args.csv.with_suffix(".fit")
    done = convert(args.csv, out, args.ftp)
    print(f"Wrote {out}: {done['strokes']} strokes, {done['distance_m']} m, about {done['minutes']} min, "
          f"{done['laps']} effort(s) as laps.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Replay a saved session through the coach with its seat readings, for the drive order (order.py).

    python3 tools/order_replay.py SESSION.strokes.json [SESSION.seat.csv] [--ref PCT --spread SD] [--every 60]

Prints the live drive order (median of the last 10 strokes, reference, cue) every --every seconds,
when the LEGS FIRST cue came on and went off, and the session's drive-order summary. --ref/--spread
stand in for the reference recent rows would give (sessions.best_order); without them the row's own.
"""

from __future__ import annotations

import argparse
import bisect
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smartrow_bridge.coach import IntervalCoach  # noqa: E402
from smartrow_bridge.protocol import StrokeCurve  # noqa: E402


def load_seat(path: str) -> tuple[list[float], list[float]]:
    ts, cms = [], []
    with open(path, encoding="ascii", errors="replace") as fh:
        next(fh, None)
        for line in fh:
            p = line.strip().split(",")
            try:
                ts.append(float(p[0])); cms.append(float(p[1]))
            except (ValueError, IndexError):
                continue
    return ts, cms


def run(strokes_path: str, seat_path: str, ref: dict | None = None, every: float = 60.0, ftp: float | None = None,
        out=print) -> dict | None:
    data = json.loads(Path(strokes_path).read_text())
    cols, st, sc = data["columns"], *load_seat(seat_path)
    coach = IntervalCoach(ftp=ftp)
    coach.seat_window = lambda a, b: list(zip(st[bisect.bisect_left(st, a):bisect.bisect_right(st, b)],
                                              sc[bisect.bisect_left(st, a):bisect.bisect_right(st, b)]))
    if ref:
        coach.order.saved = ref
    last_print, was = -1e9, False
    for i, r in enumerate(data["rows"]):
        d = dict(zip(cols, r))
        s = StrokeCurve(time=d["t"], force_n=d.get("force_n") or [], power_w=int(d.get("power_w") or 0),
                        stroke_rate_spm=d.get("spm") or 0.0, stroke_length_cm=int(d.get("length_cm") or 0),
                        stroke_count=i + 1, distance_m=int(d.get("distance_m") or 0),
                        flag_drive_s=d.get("flag_drive_s") or 0.0, flag_recovery_s=d.get("flag_recovery_s") or 0.0,
                        flag_on_t=d.get("flag_on_t") or 0.0, flag_off_t=d.get("flag_off_t") or 0.0)
        coach.add(s)
        live = coach.order.live()
        if live and live["cue"] != was:
            out(f"{d['t'] / 60:6.1f} min  LEGS FIRST {'on ' if live['cue'] else 'off'}  {live['pct']} % vs {live['ref']} %")
            was = live["cue"]
        if live and d["t"] - last_print >= every:
            out(f"{d['t'] / 60:6.1f} min  {live['pct']:3} % (reference {live['ref']} %){'  CUE' if live['cue'] else ''}")
            last_print = d["t"]
    summary = coach.session_summary().get("order")
    out(f"summary: {summary}")
    out(f"efforts: {[(i['index'], i.get('order')) for i in coach.session_summary()['intervals']]}")
    return summary


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("strokes")
    ap.add_argument("seat", nargs="?")
    ap.add_argument("--ref", type=float)
    ap.add_argument("--spread", type=float, default=1.0)
    ap.add_argument("--every", type=float, default=60.0)
    ap.add_argument("--ftp", type=float)
    a = ap.parse_args()
    seat = a.seat or a.strokes.replace(".strokes.json", ".seat.csv")
    run(a.strokes, seat, {"pct": a.ref, "spread": a.spread, "session": "given"} if a.ref is not None else None,
        a.every, a.ftp)

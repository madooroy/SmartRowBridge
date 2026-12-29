#!/usr/bin/env python3
"""Replay SmartRow CSV exports through the interval coach, to see what it would have said.

Export a session from the SmartRow app (the CSV with one row per stroke and force
columns #0-#24) and run this on any computer with Python 3.10+; nothing else is
needed. It prints the intervals the coach finds, each interval's summary line (as in
the session record) and how much of each interval each live cue was showing.

Use it to check the coach against your own rowing before relying on it, and to try
settings: the options are the same as the bridge's SRB_COACH_* settings.

With --save DIR it also writes each session's summary file, as the bridge does on the
Pi, so the web page can show it: on the Pi, --save /var/lib/smartrow-bridge/sessions
(with sudo) adds a session rowed before the coach was turned on.

Usage:
    python3 tools/coach_replay.py SESSION.csv [MORE.csv ...]
    python3 tools/coach_replay.py --start-pct 15 --sensitivity high SESSION.csv
    sudo python3 tools/coach_replay.py --save /var/lib/smartrow-bridge/sessions SESSION.csv
"""

from __future__ import annotations

import argparse
import os
import csv
import logging
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smartrow_bridge import coach, sessions  # noqa: E402
from smartrow_bridge.coach import FRESH_MAX_AGE_DAYS, GAP_S, NEW_SESSION_S, CoachSettings, IntervalCoach  # noqa: E402
from smartrow_bridge.protocol import FORCE_SAMPLES, StrokeCurve  # noqa: E402

CUE_NAMES = {"good": "LOOKS GOOD", "finish": "STRONGER FINISH", "legs": "EARLIER PUSH", "length": "LONGER STROKES", "transition": "BETTER TRANSITION",
             None: "first strokes"}


def _number(text: str | None) -> int:
    """A whole number from a CSV cell; blank or missing (no heart rate strap) is 0."""
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return 0


def _seconds(text: str | None) -> float:
    try:
        return float(text)
    except (TypeError, ValueError):
        return 0.0


def _column(row: dict, name: str):
    """A column by its name, whatever unit follows it: "Stroke length (cm)" in the pulley's exports,
    "Stroke length" in others (2 Dec 2026)."""
    for key, value in row.items():
        if key and (key.strip() == name or key.strip().startswith(name + " (")):
            return value
    return None


def strokes_from_csv(path: Path):
    """StrokeCurve per row of a SmartRow app export. Force column #0 is always 0 and skipped. Some
    exports (newer SmartRow devices) have no stroke length: it is then 0, which the coach reads as
    not measured."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            yield StrokeCurve(
                time=float(row["Second (#)"]),
                force_n=[_number(row.get(f"#{i} (N)")) for i in range(1, FORCE_SAMPLES + 1)],  # a blank cell: no force
                power_w=int(float(row["Actual power (W)"])),
                stroke_rate_spm=float(row["Stroke rate (SPM)"]),
                stroke_length_cm=_number(_column(row, "Stroke length")),  # not in every export: 0 = not measured
                work_j=float(row["Work (J)"]),
                stroke_count=int(float(row["Stroke (#)"])),
                heart_rate_bpm=_number(row.get("Heart rate (bpm)")),
                distance_m=_number(row.get("Distance (m)")),
                drive_s=_seconds(row.get("Stroke time (s)")),  # the handle's drive time; not in pulley exports
            )


def export_totals(path: Path) -> dict:
    """Start time (from the export's UTC timestamps), distance and elapsed time of a session."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    first, last = rows[0], rows[-1]
    started = datetime.strptime(first["Timestamp (UTC)"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return {"started_at": started.timestamp() - float(first["Second (#)"]),
            "distance_m": int(float(last["Distance (m)"])), "elapsed_s": int(float(last["Second (#)"]))}


def replay(path: Path, settings: CoachSettings, save_dir: Path | None = None, ftp: float | None = None,
           reference: dict | None = None, rower: str | None = None, w_prime: float | None = None) -> dict:
    """Run one export through a fresh coach (reference: the last session's fresh Easy stroke).
    Returns its intervals, live-cue counts and today's fresh Easy stroke."""
    coach = IntervalCoach(settings, ftp=ftp, reference=(lambda: reference) if reference else None)
    coach.w_prime = w_prime
    cues: dict[int, Counter] = {}
    saved: list[Path] = []
    parts = 0  # a pause longer than NEW_SESSION_S inside one export: the coach starts over, as on the
    # Pi, and the part before it is kept as its own session record rather than thrown away.
    totals = export_totals(path) if save_dir is not None else None
    last_time: float | None = None
    for stroke in strokes_from_csv(path):
        if last_time is not None and stroke.time - last_time > NEW_SESSION_S and coach.strokes_total:
            coach.state(last_time + GAP_S + 1)  # the Pi would have closed an open effort during the pause
            if save_dir is not None:
                saved.append(_save_part(coach, totals, save_dir, parts, last_time, rower))
            parts += 1
        last_time = stroke.time
        coach.add(stroke)
        st = coach.state(stroke.time)
        live = st.get("live")
        if live:
            cues.setdefault(live["index"], Counter())[live["cue"]] += 1
        elif st.get("intensity") == "Easy":  # Easy rowing: its own cue (index 0), None while learning
            cues.setdefault(0, Counter())[st.get("cue")] += 1
    coach.state(float("inf"))  # an effort still running at the end of the file
    if save_dir is not None:
        saved.append(_save_part(coach, totals, save_dir, parts, None, rower))
    summary = coach.session_summary()
    return {"intervals": coach.intervals, "cues": cues, "steady_power_w": coach.steady_power(),
            "strokes": coach.last_count, "saved": saved[-1] if saved else None, "parts": parts + 1,
            "fresh_easy": summary.get("fresh_easy"), "reference": reference, "length_note": coach.length_note}


def _save_part(coach: IntervalCoach, totals: dict, save_dir: Path, part: int, ended: float | None,
               rower: str | None = None) -> Path:
    """Save what the coach has as a session record: the whole export, or one part of it (a pause
    longer than NEW_SESSION_S splits an export, as it would a live session)."""
    first = coach.first_time or 0.0
    started_at = totals["started_at"] + (first if part else 0.0)
    elapsed = int((ended if ended is not None else totals["elapsed_s"]) - (first if part else 0.0))
    if ended is None:
        distance = totals["distance_m"]
    else:  # the export's total is the whole file's: this part's is its last stroke's metres
        distance = int(next((d for _, d, *_ in reversed(coach.stroke_log) if d), 0) or 0)
    record = sessions.build_record(coach, started_at, started_at + elapsed, True, distance, elapsed, source="replay")
    if rower:  # someone else's rows: the pictures describe them neutrally ("the rower's", not "my")
        record["rower"] = rower
    if any(r[7] for r in coach.stroke_log):  # drive times in the export: a SmartRow handle, not the pulley
        record = handle_record(record)
    return sessions.save(save_dir, record, sessions.stroke_rows(coach))


HANDLE_NOTE = ("From a SmartRow handle: its force curves are recorded differently from the pulley's, which the "
               "coach's shape checks (finish, stall after the peak, where along the stroke) were built and tested "
               "on, so those aren't judged here. Power, rate, rhythm (the handle's own drive time) and heart rate are.")


def handle_record(record: dict) -> dict:
    """A session from a SmartRow handle export: marked as such, with the pulley-only shape findings
    (curves cut off, stall after the peak, finish) left out, and a line saying why. The cards
    (web/index.html) leave the same things out for device "handle"."""
    shape = ("cut off", "stall", "finish faded", "stronger finish", "finish held", "late push", "earlier push")
    record = dict(record, device="handle")
    el = record.get("early_late")
    old_el = coach.early_late_findings(el, len(record.get("intervals") or [])) if el else []
    findings = [f for f in record.get("findings", []) if f not in old_el]
    findings = [f for f in findings if not any(w in f.lower() for w in shape)]
    if el:  # early against late without the stall or the finish, which the handle's curves can't say
        el = coach.judge_early_late(dict(el, change=dict(el["change"], finish_pct=None)), stall=False)
        record["early_late"] = el
        findings += coach.early_late_findings(el, len(record.get("intervals") or []), stall=False)
    record["findings"] = findings + [HANDLE_NOTE]
    return record


def describe(path: Path, result: dict) -> str:
    lines = [f"{path.name}: {result['strokes']} strokes, Easy about {result['steady_power_w']:.0f} W"]
    fresh, ref = result.get("fresh_easy"), result.get("reference")
    if fresh:
        lines.append(f"  fresh Easy stroke: finish {fresh['back_share']:.3f}, "
                     f"length {fresh.get('measured_length_cm', fresh['length_cm']):.0f} cm, {fresh['strokes']} strokes"
                     + (f" (last session: finish {ref['back_share']:.3f}, length {ref['length_cm']:.0f} cm)" if ref else
                        " (nothing earlier: learned today)"))
    if result.get("length_note"):
        n = result["length_note"]
        lines.append(f"  length {n['change_cm']:+d} cm against last time: "
                     + ("kept last time's" if n["kept"] else "new length reference"))
    easy = result["cues"].get(0, Counter())
    if easy:
        total = sum(easy.values())
        shares = ", ".join(f"{CUE_NAMES.get(cue, cue) if cue else 'learning'} {n * 100 // total}%"
                           for cue, n in easy.most_common())
        lines.append(f"  Easy rowing, {total} strokes: {shares}")
    if not result["intervals"]:
        lines.append("  no efforts")
    for summary in result["intervals"]:
        lines.append(f"  {summary.log_line()}")
        counts = result["cues"].get(summary.index, Counter())
        total = sum(counts.values())
        if total:
            shares = ", ".join(f"{CUE_NAMES.get(cue, cue)} {n * 100 // total}%"
                               for cue, n in counts.most_common())
            lines.append(f"      live cue: {shares}")
    if result.get("parts", 1) > 1:
        lines.append(f"  a pause of more than {NEW_SESSION_S / 60:.0f} min: {result['parts']} sessions"
                     + (", each saved" if result.get("saved") else ""))
    if result.get("saved"):
        lines.append(f"  summary saved: {result['saved']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("csv", nargs="+", type=Path, help="SmartRow app CSV export(s)")
    p.add_argument("--start-pct", type=float, default=20.0,
                   help="an interval is at least this %% above steady power (default 20; not used with --ftp, "
                        "which sets the threshold from your FTP)")
    p.add_argument("--max-min", type=float, default=5.0,
                   help="longest effort, in minutes, to count as an interval (default 5)")
    p.add_argument("--sensitivity", choices=("low", "normal", "high"), default="normal",
                   help="how readily the technique cues speak up (default normal)")
    p.add_argument("--ftp", type=float, help="your rowing FTP in watts (as SRB_COACH_FTP): efforts must reach "
                   "72%% of it (Moderate), with no time limit")
    p.add_argument("--bands", default=os.environ.get("SRB_COACH_BANDS", ""), help="where Easy, Moderate, Challenging and Max start, %% of FTP "
                   "(default SRB_COACH_BANDS if set, else Peloton's 44,72,88,116), e.g. 44,67,89,113")
    p.add_argument("--w-prime", type=float, metavar="J",
                   help="W' in J (or kJ under 1000), with --ftp as CP: adds W'bal (as SRB_COACH_W_PRIME)")
    p.add_argument("--rower", metavar="NAME",
                   help="someone else's rows: saved with their name, and the pictures speak of \"the rower\", not \"my\"")
    p.add_argument("--save", type=Path, metavar="DIR",
                   help="also write each session's summary file into DIR, as the bridge does")
    args = p.parse_args(argv)
    try:
        coach.set_bounds(coach.parse_bounds(args.bands))
    except ValueError as exc:
        p.error(f"--bands: {exc}")
    logging.disable(logging.INFO)  # the summary lines are printed below instead
    settings = CoachSettings(start_pct=args.start_pct, max_effort_s=args.max_min * 60,
                             sensitivity=args.sensitivity)
    status = 0
    # In date order, each session judged against the one before (within FRESH_MAX_AGE_DAYS), as on the Pi.
    def started(path: Path) -> float:
        try:
            return export_totals(path)["started_at"]
        except (OSError, KeyError, ValueError, IndexError):
            return 0.0
    previous: tuple[float, dict] | None = None
    for path in sorted(args.csv, key=started):
        try:
            t0 = started(path)
            ref = previous[1] if previous and t0 - previous[0] <= FRESH_MAX_AGE_DAYS * 86400 else None
            w_prime = args.w_prime * 1000 if args.w_prime and args.w_prime < 1000 else args.w_prime
            result = replay(path, settings, args.save, args.ftp, ref, args.rower, w_prime)
            if result.get("fresh_easy"):
                previous = (t0, result["fresh_easy"])
            print(describe(path, result))
        except (OSError, KeyError, ValueError) as exc:
            print(f"{path.name}: can't read it as a SmartRow export ({exc})", file=sys.stderr)
            status = 1
        print()
    return status


if __name__ == "__main__":
    sys.exit(main())

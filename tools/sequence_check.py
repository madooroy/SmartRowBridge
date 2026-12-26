#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""The drive's order for one session, from the seat sensor and the pulley (smartrow_bridge/sequence.py),
and, with a filmed row, how well that estimate matches the video.

Reads only; changes nothing. Runs on the Pi or a laptop (no numpy needed).

    python3 tools/sequence_check.py SESSION.strokes.json SESSION.seat.csv
        [--pose DIR] [--fit] [--lag CM] [--floor F] [--csv OUT.csv]

Without --pose: the measures per part of the session (the easier and harder half of its strokes
by power, and each 5 minutes). When the session followed a planned workout with named steps (the
calibration row: tools/calibration_workout.py), also by step name (LEGS FIRST against USUAL), from
the session's record beside the strokes file (or --session), leaving out each step's first 8 s.

--pose DIR: a pose_video.py --out folder for the same row (pose_strokes.json, and with --trace,
pose_trace-<clip>.csv). Each video stroke is paired with its pulley stroke, the video clock is set
to the session's by the legs (the seat reaching the back against the knees straightening), and the
estimated handle position is compared with the video's hands through each drive.

--fit (with --pose and traces): tries the estimate's two settings (sequence.py: lag_cm, floor)
and prints the ones that match the video best, to put in sequence.LAG_CM and FLOOR.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smartrow_bridge import sequence as sq  # noqa: E402

LAG_GRID = (0.0, 20.0, 40.0, 80.0, 160.0, 320.0)
FLOOR_GRID = (0.02, 0.05, 0.20)
END_GRID = (0.0, 0.05, 0.10, 0.15, 0.20)
POINTS = 12  # points compared along each drive
GROUP_S = 300.0


def load_strokes(path: str) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    cols = data.get("columns", [])
    return [dict(zip(cols, r)) for r in data.get("rows", []) if len(r) == len(cols)]


def load_trace(path: Path) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    with open(path, encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            for k, v in row.items():
                try:
                    out.setdefault(k, []).append(float(v))
                except (TypeError, ValueError):
                    out.setdefault(k, []).append(float("nan"))
    return out


def _fmt(v, unit: str = "", digits: int = 0) -> str:
    return "-" if v is None else f"{v:.{digits}f}{unit}"


def print_table(title: str, groups: list[tuple[str, list[dict]]]) -> None:
    print(f"\n{title}")
    print(f"{'part':>14} {'n':>4} {'seat':>6} {'legs%':>6} {'hand@legs':>10} {'early':>7} {'style':>6} "
          f"{'seat<load':>10} {'body':>6}")
    for name, res in groups:
        if not res:
            continue
        m = sq.summarise(res)
        print(f"{name:>14} {m['strokes']:>4} {_fmt(m['seat_cm'], 'cm'):>6} {_fmt(m['legs_pct'], '%'):>6} "
              f"{_fmt(m['handle_at_legs'], '%'):>10} {_fmt(m['early_cm'], 'cm'):>7} {_fmt(m['style_pct'], '%'):>6} "
              f"{_fmt(m['seat_before_load'], 'cm'):>10} {_fmt(m['body_s'], 's', 2):>6}")


SETTLE_S = 8.0  # workout.STEP_SETTLE_S: the start of each step (the change) is left out


def by_step_name(done: list[tuple[dict, dict]], record_path: Path) -> list[tuple[str, list[dict]]]:
    """The strokes grouped by the planned workout's step names (in order of first appearance), or []."""
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    steps = [s for s in ((record.get("workout") or {}).get("steps") or []) if (s.get("name") or "").strip()]
    if not steps:
        return []
    groups: dict[str, list[dict]] = {}
    for r, res in done:
        t = float(r["t"])
        for s in steps:
            if s["start_s"] + SETTLE_S <= t < s["end_s"]:
                groups.setdefault(s["name"].strip().upper(), []).append(res)
                break
    return list(groups.items())


def analyse(rows: list[dict], seat: sq.SeatTrace, lag: float, floor: float, end_s: float) -> list[tuple[dict, dict]]:
    out = []
    for r in rows:
        res = sq.stroke_sequence(r, seat, lag, floor, end_s)
        if res is not None:
            out.append((r, res))
    return out


def pair_video(rows: list[dict], pose: list[dict]) -> tuple[list[tuple[dict, dict]], dict[str, float]]:
    """(pulley row, video stroke) pairs, and each clip's video-to-session clock offset, set by the legs
    (each clip has its own video clock)."""
    by_t = {round(float(r["t"]), 3): r for r in rows if r.get("t") is not None}
    pairs = []
    for p in pose:
        st = p.get("session_t")
        r = by_t.get(round(float(st), 3)) if st is not None else None
        if r is not None:
            pairs.append((r, p))
    offs: dict[str, list[float]] = {}
    for r, p in pairs:
        if r.get("legs_flat_t") and p.get("legs_t") is not None:
            offs.setdefault(p.get("clip", ""), []).append(r["legs_flat_t"] - p["legs_t"])
    return pairs, {clip: statistics.median(v) for clip, v in offs.items() if len(v) >= 5}


def video_fraction(trace: dict[str, list[float]], a_t: float, fin_t: float, t: float) -> float | None:
    """Share of the hands' travel done at video time t, in the stroke from a_t (catch) to fin_t."""
    ts, hands = trace["t"], trace["hands"]

    def h(x: float) -> float:
        return sq.at(ts, hands, x)

    whole = h(a_t) - h(fin_t)
    return (h(a_t) - h(t)) / whole if whole > 0 else None


def compare(pairs, offs: dict[str, float], traces: dict[str, dict], seat: sq.SeatTrace, lag: float, floor: float,
            end_s: float = sq.END_S) -> dict:
    """Estimated vs video hands through the drives: errors in % of the stroke's length."""
    errs, at_legs = [], []
    for r, p in pairs:
        trace, off = traces.get(p.get("clip", "")), offs.get(p.get("clip", ""))
        if trace is None or off is None:
            continue
        catch, end = r.get("catch_t"), (r.get("flag_off_t") or 0) + end_s if r.get("flag_off_t") else None
        track = sq.handle_track(r.get("force_n") or [], r.get("length_cm") or 0, catch or 0, end or 0, lag, floor) \
            if catch and end else None
        if track is None:
            continue
        ts, xs = track
        length = r["length_cm"]
        a_t, fin_t = p["t"], p["finish_t"]
        for i in range(1, POINTS):
            t = catch + (end - catch) * i / POINTS
            v = video_fraction(trace, a_t, fin_t, t - off)
            if v is not None:
                errs.append(100 * sq.at(ts, xs, t) / length - 100 * v)
        legs = r.get("legs_flat_t")
        if legs:
            v = video_fraction(trace, a_t, fin_t, legs - off)
            if v is not None:
                at_legs.append((100 * sq.at(ts, xs, min(legs, end)) / length, 100 * v))
    if not errs:
        return {}
    rms = (sum(e * e for e in errs) / len(errs)) ** 0.5
    out = {"points": len(errs), "rms_pct": round(rms, 1), "bias_pct": round(statistics.fmean(errs), 1)}
    if at_legs:
        out["at_legs_est_pct"] = round(statistics.median(e for e, _ in at_legs), 1)
        out["at_legs_video_pct"] = round(statistics.median(v for _, v in at_legs), 1)
        out["at_legs_err_pct"] = round(statistics.median(abs(e - v) for e, v in at_legs), 1)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("strokes")
    ap.add_argument("seat")
    ap.add_argument("--pose", help="pose_video.py --out folder for the same row")
    ap.add_argument("--fit", action="store_true", help="fit the estimate's settings to the video (needs --trace)")
    ap.add_argument("--lag", type=float, default=sq.LAG_CM)
    ap.add_argument("--floor", type=float, default=sq.FLOOR)
    ap.add_argument("--end", type=float, default=sq.END_S, help="seconds the hands move on after the load ends")
    ap.add_argument("--csv", help="write every stroke's measures here")
    ap.add_argument("--session", help="the session's record (default: the .json beside the strokes file)")
    args = ap.parse_args()

    rows = load_strokes(args.strokes)
    seat = sq.SeatTrace.from_csv(args.seat)
    if not seat.t:
        sys.exit(f"no seat readings in {args.seat}")
    done = analyse(rows, seat, args.lag, args.floor, args.end)
    print(f"{Path(args.strokes).name}: {len(done)} of {len(rows)} strokes worked out "
          f"(estimate settings: lag {args.lag:g} cm, floor {args.floor:g}, end +{args.end:g} s)")
    if not done:
        sys.exit("nothing to show: no strokes with a seat-timed catch, legs flat and drive flag")
    powers = sorted(r.get("power_w") or 0 for r, _ in done)
    mid = statistics.median(powers)
    groups = [("easier half", [s for r, s in done if (r.get("power_w") or 0) < mid]),
              ("harder half", [s for r, s in done if (r.get("power_w") or 0) >= mid])]
    print_table(f"By power (middle {mid:.0f} W)", groups)
    t0 = float(done[0][0]["t"])
    by_time: dict[int, list[dict]] = {}
    for r, s in done:
        by_time.setdefault(int((float(r["t"]) - t0) // GROUP_S), []).append(s)
    print_table("Every 5 minutes", [(f"{int(k * GROUP_S // 60)}-{int((k + 1) * GROUP_S // 60)} min", v)
                                    for k, v in sorted(by_time.items())])
    record_path = Path(args.session) if args.session else Path(args.strokes.replace(".strokes.json", ".json"))
    named = by_step_name(done, record_path)
    if named:
        print_table("By workout step", named)
    print("\nseat = seat travel; legs% = seat travel / stroke length; hand@legs = handle travel done when the legs "
          "were flat (est.); early = handle travel beyond the seat's by then (body and arms, est.); style = BioRow's "
          "rowing style factor (est.); seat<load = seat travel before the drive flag; body = legs flat to finish.")

    if args.csv:
        keys = ["t", "power_w", "spm", "length_cm"] + list(done[0][1].keys())
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            for r, s in done:
                w.writerow({**{k: r.get(k) for k in keys[:4]}, **s})
        print(f"\nPer-stroke measures: {args.csv}")

    if not args.pose:
        return
    folder = Path(args.pose)
    pose_file = folder / "pose_strokes.json"
    if not pose_file.is_file():
        sys.exit(f"no {pose_file}")
    pose = json.loads(pose_file.read_text(encoding="utf-8"))
    pairs, offs = pair_video(rows, pose)
    print(f"\nVideo: {len(pairs)} strokes paired with the pulley")
    if not offs:
        print("Too few paired strokes with legs timed (need 5 a clip) to set the video clock.")
        return
    for clip, off in sorted(offs.items()):
        print(f"Video clock set by the legs: {clip}: session time = video time {off:+.2f} s")
    est = {round(float(r["t"]), 3): s for r, s in done}
    both = [(est[round(float(r["t"]), 3)], p) for r, p in pairs if round(float(r["t"]), 3) in est]
    for name, ek, vk in (("hands done at legs flat", "handle_at_legs", "hands_at_legs_done"),
                         ("style factor", "style_pct", "style_pct")):
        pts = [(e[ek], p[vk]) for e, p in both if e.get(ek) is not None and p.get(vk) is not None]
        if pts:
            print(f"  {name}: estimate {statistics.median(a for a, _ in pts):.0f}%, video "
                  f"{statistics.median(b for _, b in pts):.0f}% (median of {len(pts)} strokes)")
    traces = {}
    for f in folder.glob("pose_trace-*.csv"):
        stem = f.stem[len("pose_trace-"):]
        clip = next((p["clip"] for p in pose if Path(p.get("clip", "")).stem == stem), None)
        if clip:
            traces[clip] = load_trace(f)
    if not traces:
        print("No pose_trace-*.csv here: run pose_video.py with --trace to compare whole drives and to --fit.")
        return
    c = compare(pairs, offs, traces, seat, args.lag, args.floor, args.end)
    if c:
        print(f"Through the drives ({c['points']} points): estimate vs video, error {c['rms_pct']}% of the "
              f"stroke's length (rms), bias {c['bias_pct']:+}%")
        if "at_legs_err_pct" in c:
            print(f"  at legs flat: estimate {c['at_legs_est_pct']}%, video {c['at_legs_video_pct']}%, "
                  f"typical difference {c['at_legs_err_pct']}%")
    if not args.fit:
        return
    results = []
    for lag in LAG_GRID:
        for floor in FLOOR_GRID:
            for end_s in END_GRID:
                c = compare(pairs, offs, traces, seat, lag, floor, end_s)
                if c:
                    results.append((c["rms_pct"], lag, floor, end_s, c))
    results.sort(key=lambda r: r[0])
    print("\nFit (best first):")
    for rms, lag, floor, end_s, c in results[:5]:
        print(f"  lag {lag:>4g} cm, floor {floor:<4g}, end +{end_s:<4g} s: error {rms}% rms, bias {c['bias_pct']:+}%, "
              f"at legs flat {c.get('at_legs_est_pct')}% vs video {c.get('at_legs_video_pct')}%")
    if results:
        _, lag, floor, end_s, _ = results[0]
        print(f"\nBest: lag {lag:g} cm, floor {floor:g}, end +{end_s:g} s (sequence.LAG_CM, FLOOR, END_S)")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Look at a session's raw pulley records (<id>.records.csv, records.py) for the fields that are still
unexplained. Reads only.

    python3 tools/record_fields.py SESSION.records.csv [--strokes SESSION.strokes.json] [--csv OUT.csv]

Prints:
- each record type's count and how often it comes, and any record that isn't one of a-f or x/y/z;
- the 'a' record's 100 m split times (the ",NN" variant: the elapsed time, to 1/100 s, when each
  100 m was reached);
- the 'f' record's last two characters (unexplained; 15-19 while rowing, "--" when stopped, and
  they change on a once-a-second clock, not with the strokes): how they move against the stroke
  power averaged over the last 5, 15, 30, 60 and 120 s, the stroke rate and the heart rate, and
  against the Concept2 calorie rate. With --strokes, power comes from each stroke's work x rate (the
  'c' record's power lags a stroke).
--csv: one line per 'f' value change, with the power averages and rate beside it.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smartrow_bridge import protocol  # noqa: E402

WINDOWS_S = (5, 15, 30, 60, 120)


def read_records(path: str) -> list[tuple[float, bytes]]:
    out = []
    with open(path, encoding="ascii", errors="replace") as fh:
        next(fh, None)
        for line in fh:
            parts = line.strip().split(",")
            if len(parts) != 2:
                continue
            try:
                out.append((float(parts[0]), bytes.fromhex(parts[1])))
            except ValueError:
                continue
    return out


def corr(a: list[float], b: list[float]) -> float | None:
    if len(a) < 5 or len(a) != len(b):
        return None
    ma, mb = statistics.fmean(a), statistics.fmean(b)
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    den = (sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b)) ** 0.5
    return round(num / den, 2) if den else None


def kcal_per_hour(watts: float) -> float:
    """Concept2's calorie rate (the bridge's uploads use it): 4 x W x 0.8604 + 300."""
    return 4 * watts * 0.8604 + 300


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("records")
    ap.add_argument("--strokes", help="the session's .strokes.json (power, rate and heart rate per stroke)")
    ap.add_argument("--csv", help="write each 'f' value change with the power averages")
    args = ap.parse_args()

    recs = read_records(args.records)
    if not recs:
        sys.exit(f"no records in {args.records}")
    span = recs[-1][0] - recs[0][0]
    kinds: Counter = Counter()
    odd: Counter = Counter()
    splits: dict[int, str] = {}
    f_vals: list[tuple[float, int]] = []
    last_f = None
    c_power: list[tuple[float, float]] = []
    for t, raw in recs:
        if len(raw) != protocol.PACKET_LENGTH or raw[0] not in protocol.PACKET_TYPES:
            odd[raw[:8].decode("ascii", "replace")] += 1
            continue
        p = protocol.decode_packet(raw)
        k = chr(p[0])
        kinds[k] += 1
        body = p[6:14].decode("ascii", "replace")
        if k == "a" and "," in body:
            dist = int(p[1:6]) if p[1:6].isdigit() else None
            if dist is not None:
                splits.setdefault(dist // 100 * 100, body.strip())
        elif k == "f":
            v = body[6:8]
            if v != last_f:
                last_f = v
                if v.strip().isdigit():
                    f_vals.append((t, int(v)))
        elif k == "c" and body[0:3].strip().isdigit():
            c_power.append((t, float(body[0:3])))

    print(f"{Path(args.records).name}: {len(recs)} records over {span / 60:.1f} min")
    for k, n in sorted(kinds.items()):
        print(f"  '{k}': {n} ({n / span:.2f} a second)" if span else f"  '{k}': {n}")
    if odd:
        print("  other records: " + ", ".join(f"{s!r} x{n}" for s, n in odd.most_common(10)))
    if splits:
        print("\n100 m split times ('a' records with ','):")
        print("  " + "  ".join(f"{d} m {s[:3].lstrip('0') or '0'}:{s[3:5]}.{s[6:8]}" for d, s in sorted(splits.items())[:20]))

    power: list[tuple[float, float, float, float]] = []  # (t, watts, spm, hr)
    if args.strokes:
        data = json.loads(Path(args.strokes).read_text(encoding="utf-8"))
        cols = data.get("columns", [])
        for r in data.get("rows", []):
            d = dict(zip(cols, r))
            if d.get("t") is not None and d.get("power_w") is not None:
                power.append((float(d["t"]), float(d["power_w"]), float(d.get("spm") or 0), float(d.get("heart_rate") or 0)))
    else:
        power = [(t, w, 0.0, 0.0) for t, w in c_power]
    if not f_vals:
        print("\nNo 'f' values with digits in this session.")
        return
    on_tick = sum(1 for t, _ in f_vals if abs((t - f_vals[0][0]) - round(t - f_vals[0][0])) < 0.06)
    print(f"\n'f' last two characters: {len(f_vals)} changes, range {min(v for _, v in f_vals)}-"
          f"{max(v for _, v in f_vals)}; {on_tick} of {len(f_vals)} on a whole-second clock from the first")
    if not power:
        return
    rows = []
    for t, v in f_vals:
        row = {"t": round(t, 2), "f": v}
        for w in WINDOWS_S:
            sel = [p for p in power if t - w <= p[0] <= t]
            row[f"w{w}"] = round(statistics.fmean(p[1] for p in sel), 1) if sel else None
        recent = [p for p in power if t - 15 <= p[0] <= t]
        row["spm"] = round(statistics.fmean(p[2] for p in recent), 1) if recent else None
        row["hr"] = round(statistics.fmean(p[3] for p in recent), 1) if recent and any(p[3] for p in recent) else None
        rows.append(row)
    print("  correlation with:")
    for key in [f"w{w}" for w in WINDOWS_S] + ["spm", "hr"]:
        pts = [(r["f"], r[key]) for r in rows if r.get(key) is not None]
        c = corr([a for a, _ in pts], [b for _, b in pts])
        label = f"power, last {key[1:]} s" if key.startswith("w") else ("stroke rate" if key == "spm" else "heart rate")
        print(f"    {label:<20} {c if c is not None else '-'}")
    pts = [(r["f"], kcal_per_hour(r["w30"])) for r in rows if r.get("w30") is not None]
    if pts:
        ratio = statistics.median(b / a for a, b in pts if a)
        print(f"    Concept2 kcal/h over 30 s is about {ratio:.0f} x the value (if it were a calorie rate, "
              f"this ratio would hold steady: spread {statistics.pstdev(b / a for a, b in pts if a):.0f})")
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print(f"\n'f' changes with power averages: {args.csv}")


if __name__ == "__main__":
    main()

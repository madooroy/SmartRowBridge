# SPDX-License-Identifier: GPL-3.0-only
"""The drive's order (legs, then body, then arms), from the seat sensor and the pulley together.

Rowing biomechanics splits the handle's travel into three parts (Kleshnev; BioRow's ergometer
system measures them with string sensors on the handle, the seat and the shoulders):

    handle travel = legs (the seat) + trunk (shoulders against the seat) + arms (handle against
    the shoulders)

Here the seat sensor (seat.py, ~100 readings a second) gives the legs directly. The pulley gives
the stroke's length and its force at fixed distances along it (coach.SAMPLE_CM apart), but not
WHEN the handle was where. That is estimated (handle_track): on a water rower the paddle's drag
rises with its speed, so where the force is high the handle moves fast and where it is low it
moves slowly. The time each 5.8 cm took is then known up to one scale, which the measured drive
time (the seat leaving the front stop to the load ending, plus END_S: the hands still travel a little
after the load ends) fixes. The settings were fitted to video by tools/sequence_check.py --fit
(pose_video.py --trace):

    lag_cm    the water and paddle take force to speed up, so speed trails force: force is
              smoothed along the stroke over this many cm (0 = drag only)
    floor     no stretch of the drive is slower than this share of the fastest force (the first
              sample is often 0 N, and a handle at 0 N would never move)

Per stroke (stroke_sequence):

    seat_cm          how far the seat travelled (catch to legs flat), measured
    legs_pct         seat travel as % of the stroke's length (the legs' share of the handle's travel),
                     measured
    handle_at_legs   % of the stroke's length the handle had covered when the legs were flat, estimated
    early_cm         handle travel beyond the seat's by the time the legs were flat: body and arms
                     joining in before the legs were done, cm, estimated (0 would be legs alone)
    style_pct        BioRow's "rowing style factor": seat travel as % of handle travel over the first
                     20 % of the drive's time, estimated (BioRow: ~90 % ideal, below ~80 % = grabbing
                     or opening the back early, above 100 % = legs moving off too fast)
    seat_before_load the seat's travel before the drive flag came on, cm, measured (the flag edges are
                     only good to about 0.1 s, so this is a guide)
    body_s           legs flat to the finish (the load ending), s, measured

The estimate is for following the trend and comparing strokes, and its two settings are fitted
to Marc's own video. Nothing here is used live by the coach yet.
"""

from __future__ import annotations

import bisect
import math
import statistics
from collections.abc import Sequence

SAMPLE_CM = 5.8  # coach.SAMPLE_CM: handle travel between force samples
DRIVE_END_FRACTION = 0.05  # coach.DRIVE_END_FRACTION: the drive ends at the last sample above this share of the peak
LAG_CM = 80.0  # handle_track's default lag (fitted to the 10 Nov 2026 video: tools/sequence_check.py --fit)
FLOOR = 0.05  # handle_track's default floor (makes little difference with the lag)
END_S = 0.10  # the hands still move this long after the load ends (flag off): filmed 10 Nov 2026, 0.1-0.2 s;
#               fitted with LAG_CM to the 10 Nov video (error ~7 % of the stroke, at legs flat 68 % vs 67 %)
STYLE_SHARE = 0.20  # BioRow's rowing style factor: the first 20 % of the drive
MIN_SEAT_CM = 15.0  # phases.MIN_TRAVEL_CM: less seat travel than this is no leg drive (arms-only drill)
MAX_GAP_S = 0.15  # phases.MAX_GAP_S: a longer gap in the seat readings during the drive: no result
SMOOTH = 5  # phases.SMOOTH: seat readings averaged (the lidar reads whole cm)


def drive_end(force: Sequence[float]) -> int:
    """The last sample of the drive (as coach.drive_end)."""
    top = max(force) if force else 0
    if top <= 0:
        return 0
    return max(i for i, f in enumerate(force) if f > DRIVE_END_FRACTION * top)


def handle_track(force: Sequence[float], length_cm: float, t0: float, t1: float,
                 lag_cm: float = LAG_CM, floor: float = FLOOR) -> tuple[list[float], list[float]] | None:
    """Estimated (times, handle cm from the catch) at the edges of each force sample's stretch,
    from t0 (the catch) to t1 (the finish), covering length_cm. None when it can't be worked out."""
    if not force or length_cm <= 0 or t1 <= t0:
        return None
    end = drive_end(force)
    f = [max(0.0, float(x)) for x in force[:end + 1]]
    top = max(f) if f else 0.0
    if top <= 0 or end < 3:
        return None
    dx = length_cm / len(f)  # the stretches, scaled so they add up to the measured length
    w, acc = [], f[0]
    keep = math.exp(-dx / lag_cm) if lag_cm > 0 else 0.0
    for x in f:
        acc = keep * acc + (1 - keep) * x  # speed trails force by about lag_cm
        w.append(max(acc, floor * top))
    slow = [dx / math.sqrt(v) for v in w]  # time per stretch, up to one scale (speed ~ sqrt(force))
    k = (t1 - t0) / sum(slow)
    ts, xs = [t0], [0.0]
    for i, s in enumerate(slow):
        ts.append(ts[-1] + s * k)
        xs.append(dx * (i + 1))
    ts[-1] = t1
    return ts, xs


def at(ts: Sequence[float], xs: Sequence[float], t: float) -> float:
    """xs at time t, by straight lines between the points (held at the ends)."""
    if t <= ts[0]:
        return xs[0]
    if t >= ts[-1]:
        return xs[-1]
    j = bisect.bisect_right(ts, t)
    a, b = ts[j - 1], ts[j]
    return xs[j - 1] + (xs[j] - xs[j - 1]) * ((t - a) / (b - a) if b > a else 1.0)


class SeatTrace:
    """A session's seat readings (seat.csv: t, cm, strength), smoothed as phases.py does."""

    def __init__(self, ts: Sequence[float], cms: Sequence[float]) -> None:
        pairs = sorted(zip(ts, cms))
        self.t = [p[0] for p in pairs]
        raw = [float(p[1]) for p in pairs]
        n, half = len(raw), SMOOTH // 2
        self.cm = [sum(raw[max(0, i - half):min(n, i + half + 1)]) / (min(n, i + half + 1) - max(0, i - half))
                   for i in range(n)]

    @classmethod
    def from_csv(cls, path: str) -> "SeatTrace":
        ts, cms = [], []
        with open(path, encoding="ascii", errors="replace") as fh:
            next(fh, None)
            for line in fh:
                parts = line.strip().split(",")
                if len(parts) < 2:
                    continue
                try:
                    ts.append(float(parts[0]))
                    cms.append(float(parts[1]))
                except ValueError:
                    continue
        return cls(ts, cms)

    def cm_at(self, t: float) -> float | None:
        """Seat cm at time t, or None outside the readings or across a gap."""
        if not self.t or t < self.t[0] or t > self.t[-1]:
            return None
        j = bisect.bisect_left(self.t, t)
        if j == 0:
            return self.cm[0]
        if j >= len(self.t):
            return self.cm[-1]
        a, b = self.t[j - 1], self.t[j]
        if b - a > MAX_GAP_S:
            return None
        return self.cm[j - 1] + (self.cm[j] - self.cm[j - 1]) * ((t - a) / (b - a) if b > a else 0.0)

    def gap_between(self, a: float, b: float) -> bool:
        """True if the readings have a gap longer than MAX_GAP_S anywhere from a to b."""
        i = bisect.bisect_left(self.t, a)
        j = bisect.bisect_right(self.t, b)
        if i == 0 or j >= len(self.t):
            return True
        part = self.t[i - 1:j + 1]
        return any(y - x > MAX_GAP_S for x, y in zip(part, part[1:]))


def stroke_sequence(row: dict, seat: SeatTrace, lag_cm: float = LAG_CM, floor: float = FLOOR,
                    end_s: float = END_S) -> dict | None:
    """The measures above for one stroke (a strokes-file row as a dict), or None without a
    seat-timed catch and legs flat, a drive flag, a usable seat trace or a force curve."""
    catch, legs = row.get("catch_t"), row.get("legs_flat_t")
    on, off = row.get("flag_on_t"), row.get("flag_off_t")
    length, force = row.get("length_cm") or 0, row.get("force_n") or []
    if not (catch and legs and on and off and length and force) or not catch < legs <= off + 0.35:
        return None
    if off <= catch or seat.gap_between(catch, legs):
        return None
    s0, s_legs = seat.cm_at(catch), seat.cm_at(legs)
    if s0 is None or s_legs is None:
        return None
    seat_cm = s0 - s_legs  # the lidar is behind the seat: the drive brings the seat closer
    if seat_cm < MIN_SEAT_CM:
        return None
    end = off + end_s
    track = handle_track(force, length, catch, end, lag_cm, floor)
    if track is None:
        return None
    ts, xs = track
    h_legs = at(ts, xs, min(legs, end))
    t20 = catch + STYLE_SHARE * (end - catch)
    h20, s20 = at(ts, xs, t20), seat.cm_at(t20)
    s_on = seat.cm_at(on)
    return {
        "seat_cm": round(seat_cm, 1),
        "legs_pct": round(100 * seat_cm / length, 1),
        "handle_at_legs": round(100 * h_legs / length, 1),
        "early_cm": round(h_legs - seat_cm, 1),
        "style_pct": round(100 * (s0 - s20) / h20, 1) if s20 is not None and h20 > 1 else None,
        "seat_before_load": round(s0 - s_on, 1) if s_on is not None and on >= catch else 0.0,
        "body_s": round(off - legs, 3),  # legs flat to the load ending (as phases.py)
    }


def summarise(results: Sequence[dict]) -> dict:
    """Medians of each measure over strokes (None where none had it), with the stroke count."""
    out: dict = {"strokes": len(results)}
    for k in ("seat_cm", "legs_pct", "handle_at_legs", "early_cm", "style_pct", "seat_before_load", "body_s"):
        v = [r[k] for r in results if r.get(k) is not None]
        out[k] = round(statistics.median(v), 3 if k == "body_s" else 1) if v else None
    return out

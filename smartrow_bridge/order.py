# SPDX-License-Identifier: GPL-3.0-only
"""Drive order: how much of the handle's travel is done when the legs go flat, stroke by stroke.

The technique guides give the order of the drive (legs, then the body as the legs are nearly
straight, then the arms: docs/form-targets.md, "Drive order"), not a number for it. So this is a
personal measure: each stroke's share of the handle's travel done at legs flat (sequence.py, from
the seat sensor's legs-flat moment and the handle's position estimated from the pulley's force
curve), lower meaning the legs did more of the drive before the body and arms joined in. Checked
against side-on video on 27 and 29 Dec 2026 (pose `hands_at_legs_done`): r = 0.61 and 0.80 per
stroke, and the same order of the parts of a row.

- Reference: your best stretch of rowing (the lowest median over REF_WINDOW strokes, Easy rowing
  only), as the middle of your last few rows' (sessions.best_order); this row's own only while there
  is none saved (the first rows). Not simply the lowest: a drill done well sets a level the normal
  stroke doesn't reach yet, and against it the cue would never go off.
- Live: the median of the last LIVE_N strokes, against the reference.
- Cue (LEGS FIRST): on when that median is more than the margin above the reference, off again when
  it is back within half of it. A nudge, not a standing sign: shown for CUE_SHOW strokes at most, then
  it rests CUE_REST strokes before it can come again (still off: it comes back). The margin is your
  own stroke-to-stroke spread (the spread of LIVE_N-stroke medians in your reference stretch, times
  SPREAD_K), between MIN_MARGIN and MAX_MARGIN points.
  MIN_MARGIN is a noise floor for the measure (the seat reads whole centimetres), not a target.
- Only in Easy rowing, and only where it can be seen (in place of LOOKS GOOD: not over another cue, the
  drift note or in Recovery): `showable`. Efforts change the measure with the force (replays of 27 and
  29 Dec: a few points higher), so they get no cue. While hidden, the nudge isn't used up or counted.
- Without a seat sensor nothing is measured, and nothing here shows; if it goes quiet mid-row, the live
  value and the cue go after STALE_STROKES strokes, and a pause (coach GAP_S) clears them too.
"""

from __future__ import annotations

import statistics
from collections import deque

LIVE_N = 10  # strokes in the live median
REF_WINDOW = 75  # strokes in a reference stretch (about 5 minutes at Easy, 15-19 spm)
MIN_REF_STROKES = 40  # a row needs this many measured Easy strokes before it can be a reference
SPREAD_K = 2.0  # the margin: this many spreads of the live median in the reference stretch
MIN_MARGIN = 3.0  # points: never a smaller margin (the measure's own noise)
MAX_MARGIN = 8.0  # points: never a larger one (a ragged reference stretch shouldn't silence the cue)
REF_EVERY = 10  # this row's best stretch is looked for again every this many Easy strokes
WARM_UP_STROKES = 75  # no cue in the first strokes of a row (the warm-up: about 5 minutes at Easy)
CUE_SHOW = 20  # strokes the cue stays up at most (about a minute at Easy)
CUE_REST = 40  # strokes before it can come up again
STALE_STROKES = 5  # strokes in a row without a measure (the seat sensor gone quiet): the live value goes


def measure(row: dict, readings) -> float | None:
    """One stroke's share of the handle's travel at legs flat (%), or None. row as sequence.stroke_sequence
    takes it; readings: the seat sensor's (time, cm) around the stroke."""
    from . import sequence
    if not readings:
        return None
    trace = sequence.SeatTrace([t for t, _ in readings], [cm for _, cm in readings])
    result = sequence.stroke_sequence(row, trace)
    return result["handle_at_legs"] if result else None


def best_stretch(values: list[float], window: int = REF_WINDOW) -> tuple[float, float] | None:
    """(lowest median over `window` consecutive values, the spread of LIVE_N-medians in that stretch),
    or None with fewer than MIN_REF_STROKES values (a short row's best stretch is the whole row)."""
    if len(values) < MIN_REF_STROKES:
        return None
    w = min(window, len(values))
    best, at = None, 0
    for i in range(0, len(values) - w + 1):  # the lowest median; of equal ones, the lowest mean (so the
        part = values[i:i + w]                # stretch sits inside the good rowing, not across its edge)
        key = (statistics.median(part), sum(part) / w)
        if best is None or key < best:
            best, at = key, i
    best = best[0]
    part = values[at:at + w]
    meds = [statistics.median(part[j:j + LIVE_N]) for j in range(0, len(part) - LIVE_N + 1)]
    spread = statistics.pstdev(meds) if len(meds) > 1 else 0.0
    return round(best, 1), round(spread, 2)


class DriveOrder:
    """The live measure, the reference and the cue for one row."""

    def __init__(self, saved: dict | None = None) -> None:
        # saved: {"pct", "spread", "session"} from recent rows (sessions.best_order), or None
        self.saved = saved
        self.values: list[tuple[float, float, bool]] = []  # (time, %, Easy rowing)
        self.recent: deque[float] = deque(maxlen=LIVE_N)  # the bar: the last strokes, any intensity
        self.easy_recent: deque[float] = deque(maxlen=LIVE_N)  # the cue: the last Easy strokes in a row
        self.cue = False
        self.cue_times: list[float] = []  # when the cue came on
        self.off = False  # the drive order is off (above the reference by the margin), cue shown or resting
        self.shown = 0  # strokes the cue has been up (seen)
        self.showable = False  # the last stroke's: the cue could be seen (Easy rowing, LOOKS GOOD)
        self.missed = 0  # strokes in a row without a measure
        self.rest = 0  # strokes left before it can come up again
        self._own: tuple[int, tuple[float, float] | None] = (-1, None)  # (Easy strokes then, best stretch)

    def own_best(self) -> tuple[float, float] | None:
        """This row's best stretch so far, worked out again every REF_EVERY Easy strokes (it is a scan)."""
        easy = [v for _, v, e in self.values if e]
        if self._own[0] < 0 or len(easy) - self._own[0] >= REF_EVERY:
            self._own = (len(easy), best_stretch(easy))
        return self._own[1]

    def reference(self) -> dict | None:
        """{"pct", "spread", "from"}: the saved reference (recent rows), else this row's best so far, else None."""
        saved = self.saved if self.saved and self.saved.get("pct") is not None else None
        if saved:
            return {"pct": saved["pct"], "spread": saved.get("spread") or 0.0, "from": saved.get("session")}
        own = self.own_best()
        if own:
            return {"pct": own[0], "spread": own[1], "from": "this row"}
        return None

    @staticmethod
    def margin(ref: dict) -> float:
        return max(MIN_MARGIN, min(MAX_MARGIN, SPREAD_K * (ref.get("spread") or 0.0)))

    def pause(self) -> None:
        """A pause in the row: the live value and the cue start again with the next strokes."""
        self.recent.clear()
        self.easy_recent.clear()
        self.cue = self.off = False
        self.missed = 0

    def not_easy_from(self, t0: float) -> None:
        """The strokes from t0 on belong to an effort (it began a few strokes back): not Easy."""
        for k in range(len(self.values) - 1, -1, -1):
            t, v, e = self.values[k]
            if t < t0:
                break
            if e:
                self.values[k] = (t, v, False)

    def shown_now(self) -> bool:
        """The cue is up and can be seen."""
        return self.cue and self.showable

    def add(self, t: float, pct: float | None, easy: bool, showable: bool = True) -> None:
        """One stroke's measure (None: not measured, e.g. no seat reading); easy: Easy rowing (not an
        effort, not its recovery), the only strokes a reference is taken from; showable: the cue
        could be seen on this stroke (see the module notes)."""
        self.showable = showable
        if pct is None:
            self.missed += 1
            if self.missed >= STALE_STROKES:
                self.pause()
            return
        self.missed = 0
        self.values.append((t, pct, easy))
        self.recent.append(pct)
        if not easy:  # an effort or its recovery: judged afresh from LIVE_N Easy strokes after it
            self.easy_recent.clear()
            self.cue = self.off = False
            return
        self.easy_recent.append(pct)
        ref = self.reference()
        if ref is None or len(self.easy_recent) < LIVE_N or len(self.values) < WARM_UP_STROKES:
            self.cue = False
            return
        live, m = statistics.median(self.easy_recent), self.margin(ref)
        if not self.off and live > ref["pct"] + m:
            self.off = True
        elif self.off and live <= ref["pct"] + m / 2:
            self.off = False
        if self.rest:
            self.rest -= 1
        if self.cue:
            if showable:
                self.shown += 1
            if not self.off or self.shown >= CUE_SHOW:
                self.cue, self.rest = False, CUE_REST  # (rests either way: no flicker on the line)
        elif self.off and not self.rest and showable:
            self.cue, self.shown = True, 0
            self.cue_times.append(t)

    def live(self) -> dict | None:
        """For the screens: {"pct", "ref", "cue"}, or None before LIVE_N measured strokes."""
        if len(self.recent) < LIVE_N:
            return None
        ref = self.reference()
        return {"pct": round(statistics.median(self.recent)), "ref": round(ref["pct"]) if ref else None,
                "cue": self.shown_now()}

    def between(self, t0: float, t1: float) -> list[float]:
        return [v for t, v, _ in self.values if t0 <= t <= t1]

    def summary(self, first_time: float | None) -> dict | None:
        """For the session record: the median of the Easy strokes (all strokes if none), this row's best
        stretch, the reference used, the cue's times; None under MIN_REF_STROKES measured strokes."""
        if len(self.values) < MIN_REF_STROKES:
            return None
        vals = [v for _, v, _ in self.values]
        easy = [v for _, v, e in self.values if e]
        own = best_stretch(easy)
        ref = self.reference()
        return {
            "median": round(statistics.median(easy if len(easy) >= LIVE_N else vals), 1),
            "strokes": len(vals),
            "best": own[0] if own else None,
            "best_spread": own[1] if own else None,
            "reference": ref["pct"] if ref else None,
            "cue_at_s": [round(t - (t if first_time is None else first_time)) for t in self.cue_times],
        }


def thirds(values: list[float]) -> tuple[float, float] | None:
    """(median of the first third, of the last third) of an effort's strokes, or None if too few."""
    if len(values) < 6:
        return None
    k = len(values) // 3
    return round(statistics.median(values[:k]), 1), round(statistics.median(values[-k:]), 1)


def findings(summary: dict | None) -> list[str]:
    """One line for the session's findings: the row's middle, its best stretch, the reference, the cue."""
    if not summary or summary.get("median") is None:
        return []
    text = (f"Legs first (seat sensor): the handle had done {summary['median']:.0f}% of its travel when your legs "
            f"went flat (the middle of your Easy strokes)")
    if summary.get("best") is not None:
        text += f"; your best 75 strokes {summary['best']:.0f}%"
    if summary.get("reference") is not None:
        text += f", against your reference {summary['reference']:.0f}%"
    n = len(summary.get("cue_at_s") or [])
    if n:
        text += f". LEGS FIRST came up {n} time{'s' if n != 1 else ''}."
    elif summary.get("reference") is not None and (summary.get("strokes") or 0) >= WARM_UP_STROKES:
        text += ". LEGS FIRST never came up."
    else:
        text += "."
    return [text]

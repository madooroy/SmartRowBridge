import json
import tempfile
import time
import unittest
from pathlib import Path

from smartrow_bridge import order, sessions


def feed(d, values, easy=True, t0=0.0):
    for k, v in enumerate(values):
        d.add(t0 + k * 3.5, v, easy)


def off_row(showable=True):
    d = order.DriveOrder({"pct": 60.0, "spread": 1.0})
    feed(d, [60.0] * order.WARM_UP_STROKES)
    return d


class SeenAndStaleTest(unittest.TestCase):
    def test_hidden_cue_not_started_or_counted(self):
        d = off_row()
        n = len(d.values)
        for k in range(100):
            d.add((n + k) * 3.5, 75.0, True, showable=False)
        self.assertEqual(d.cue_times, [])
        self.assertFalse(d.shown_now())
        d.add((n + 100) * 3.5, 75.0, True, showable=True)
        self.assertTrue(d.shown_now())
        self.assertEqual(len(d.cue_times), 1)

    def test_hidden_mid_cue_is_not_used_up(self):
        d = off_row()
        n = len(d.values)
        feed(d, [75.0] * 8, t0=n * 3.5)
        self.assertTrue(d.cue)
        shown = d.shown
        for k in range(50):
            d.add(1e4 + k, 75.0, True, showable=False)
        self.assertTrue(d.cue)
        self.assertEqual(d.shown, shown)
        self.assertFalse(d.live()["cue"])  # up, but not seen: the bar stays green

    def test_seat_dropout_ages_out(self):
        d = off_row()
        n = len(d.values)
        feed(d, [75.0] * 8, t0=n * 3.5)
        self.assertTrue(d.cue)
        for k in range(order.STALE_STROKES):
            d.add(1e4 + k, None, True)
        self.assertFalse(d.cue)
        self.assertIsNone(d.live())

    def test_pause_clears(self):
        d = off_row()
        feed(d, [75.0] * 8, t0=1e4)
        d.pause()
        self.assertFalse(d.cue)
        self.assertIsNone(d.live())


class EffortTest(unittest.TestCase):
    def test_effort_above_margin_then_easy_in_between_gives_no_cue(self):
        d = off_row()  # ref 60, margin 3: on above 63, off at or under 61.5
        n = len(d.values)
        for k in range(30):  # an effort, well above
            d.add((n + k) * 3.5, 70.0, False)
        self.assertFalse(d.cue)
        for k in range(40):  # Easy again, between half and full margin
            d.add((n + 30 + k) * 3.5, 62.5, True)
        self.assertEqual(d.cue_times, [])


class CoachWiringTest(unittest.TestCase):
    def test_effort_strokes_are_never_easy(self):
        from tests.test_coach import FULL, STEADY, Rower
        r = Rower()
        seat = {"catch": 0.0, "legs": 0.0, "knees_before": None, "peak_v": 0.0, "peak_t": 0.0}
        r.coach._seat_events = lambda st: {**seat, "order": float(st.time)}  # every stroke measured
        plan = [(60, 110, STEADY, 115)]
        for _ in range(3):
            plan += [(21, 152, FULL, 119), (40, 110, STEADY, 115)]
        for n, w, c, length in plan:
            r.row(n, w, c, length)
        efforts = [(i.started_at, i.started_at + i.duration_s) for i in r.coach.intervals]
        self.assertEqual(len(efforts), 3)
        for t, _, easy in r.coach.order.values:
            if easy:
                self.assertFalse(any(a - 0.01 <= t <= b for a, b in efforts), (t, efforts))

    def test_with_order_only_replaces_looks_good(self):
        from smartrow_bridge.coach import IntervalCoach
        c = IntervalCoach()
        c.order.cue, c.order.showable = True, True
        self.assertEqual(c._with_order("good"), "order")
        self.assertEqual(c._with_order("finish"), "finish")
        self.assertIsNone(c._with_order(None))
        c.order.showable = False
        self.assertEqual(c._with_order("good"), "good")

    def test_reset_gives_a_fresh_order(self):
        from smartrow_bridge.coach import IntervalCoach
        c = IntervalCoach()
        c.order.add(0, 60.0, True)
        c.reset()
        self.assertEqual(c.order.values, [])

    def test_no_seat_no_order(self):
        from tests.test_sessions import saturday
        summary = saturday().coach.session_summary()
        self.assertIsNone(summary["order"])
        self.assertFalse(any("Legs first" in f for f in summary["findings"]))


class BestStretchTest(unittest.TestCase):
    def test_too_few(self):
        self.assertIsNone(order.best_stretch([60.0] * (order.MIN_REF_STROKES - 1)))

    def test_lowest_stretch(self):
        values = [70.0] * 100 + [60.0] * 80 + [70.0] * 50
        best, spread = order.best_stretch(values)
        self.assertEqual(best, 60.0)
        self.assertEqual(spread, 0.0)

    def test_short_row_uses_whole_row(self):
        self.assertEqual(order.best_stretch([65.0] * 50)[0], 65.0)


class DriveOrderTest(unittest.TestCase):
    def test_no_reference_no_cue(self):
        d = order.DriveOrder()
        feed(d, [80.0] * 30)
        self.assertFalse(d.cue)
        self.assertIsNone(d.reference())
        self.assertEqual(d.live(), {"pct": 80, "ref": None, "cue": False})

    def test_none_is_skipped(self):
        d = order.DriveOrder()
        d.add(0, None, True)
        self.assertEqual(d.values, [])
        self.assertIsNone(d.live())
        self.assertIsNone(d.summary(0))

    def test_saved_reference_comes_first(self):
        d = order.DriveOrder({"pct": 65.0, "spread": 1.0, "session": "x"})
        feed(d, [55.0] * 80)  # this row better than the saved: the saved still counts
        self.assertEqual(d.reference()["pct"], 65.0)

    def test_no_cue_in_warm_up(self):
        d = order.DriveOrder({"pct": 60.0, "spread": 1.0})
        feed(d, [75.0] * (order.WARM_UP_STROKES - 1))
        self.assertFalse(d.cue)
        self.assertEqual(d.cue_times, [])

    def test_cue_is_a_nudge_with_rest(self):
        d = order.DriveOrder({"pct": 60.0, "spread": 1.0})
        feed(d, [60.0] * order.WARM_UP_STROKES)
        self.assertFalse(d.cue)
        start = len(d.values)
        shown = []
        for k in range(200):  # off the whole time
            d.add((start + k) * 3.5, 75.0, True)
            shown.append(d.cue)
        first = shown.index(True)
        run = shown[first:].index(False)
        self.assertLessEqual(run, order.CUE_SHOW + 1)
        gap = shown[first + run:].index(True)
        self.assertGreaterEqual(gap, order.CUE_REST)
        self.assertGreaterEqual(len(d.cue_times), 2)

    def test_cue_goes_when_back_within_half_margin(self):
        d = order.DriveOrder({"pct": 60.0, "spread": 0.0})  # margin = MIN_MARGIN
        feed(d, [60.0] * order.WARM_UP_STROKES)
        n = len(d.values)
        feed(d, [70.0] * 8, t0=n * 3.5)
        self.assertTrue(d.cue)
        n = len(d.values)
        feed(d, [61.0] * order.LIVE_N, t0=n * 3.5)
        self.assertFalse(d.cue)

    def test_margin_limits(self):
        self.assertEqual(order.DriveOrder.margin({"spread": 0.1}), order.MIN_MARGIN)
        self.assertEqual(order.DriveOrder.margin({"spread": 10}), order.MAX_MARGIN)
        self.assertEqual(order.DriveOrder.margin({"spread": 2}), 4.0)

    def test_own_reference_from_easy_only(self):
        d = order.DriveOrder()
        feed(d, [50.0] * 60, easy=False)  # an effort: not a reference
        self.assertIsNone(d.reference())
        feed(d, [66.0] * 60, t0=1000)
        self.assertEqual(d.reference()["pct"], 66.0)

    def test_summary(self):
        d = order.DriveOrder({"pct": 60.0, "spread": 1.0})
        feed(d, [60.0] * 80 + [75.0] * 40, t0=100.0)
        self.assertIsNone(order.DriveOrder().summary(0))
        s = d.summary(100.0)
        self.assertEqual(s["strokes"], 120)
        self.assertEqual(s["best"], 60.0)
        self.assertEqual(s["reference"], 60.0)
        self.assertTrue(s["cue_at_s"])
        self.assertTrue(all(t >= 0 for t in s["cue_at_s"]))

    def test_thirds(self):
        self.assertIsNone(order.thirds([1, 2, 3]))
        self.assertEqual(order.thirds([60, 60, 70, 70, 80, 80]), (60, 80))


class FindingsTest(unittest.TestCase):
    def test_line(self):
        self.assertEqual(order.findings(None), [])
        line = order.findings({"median": 72.0, "best": 69.6, "reference": 65.0, "cue_at_s": [10, 20]})[0]
        self.assertIn("72%", line)
        self.assertIn("reference 65%", line)
        self.assertIn("2 times", line)
        self.assertIn("never", order.findings({"median": 60.0, "best": None, "reference": 60.0, "strokes": 100, "cue_at_s": []})[0])
        self.assertNotIn("never", order.findings({"median": 60.0, "best": None, "reference": None, "strokes": 100, "cue_at_s": []})[0])


class BestOrderTest(unittest.TestCase):
    def write(self, folder, stamp, started, best, drill=False):
        rec = {"id": stamp, "started_at": started, "drill": drill,
               "order": {"median": best + 3, "best": best, "best_spread": 1.0}}
        Path(folder, f"{stamp}.json").write_text(json.dumps(rec))

    def test_middle_of_recent_rows(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as d:
            for k, best in enumerate([70.0, 62.0, 66.0]):
                self.write(d, f"2026-12-2{k}T0600", now - (3 - k) * 86400, best)
            self.write(d, "2026-12-23T0600", now - 3600, 50.0, drill=True)  # drills don't count
            ref = sessions.best_order(d, now)
            self.assertEqual(ref["pct"], 66.0)
            self.assertEqual(ref["rows"], 3)

    def test_none_and_old(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(sessions.best_order(d, now))
            self.write(d, "2026-10-01T0600", now - 60 * 86400, 60.0)
            self.assertIsNone(sessions.best_order(d, now))

    def test_progress_point(self):
        self.assertEqual(sessions._order_point({"order": {"median": 66.5, "best": 63.0}}),
                         {"order_pct": 66.5, "order_best": 63.0})
        self.assertEqual(sessions._order_point({"drill": True, "order": {"median": 60}}), {})
        self.assertEqual(sessions._order_point({}), {})


if __name__ == "__main__":
    unittest.main()

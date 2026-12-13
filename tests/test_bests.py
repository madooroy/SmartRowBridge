"""Bests so far and steadiness (sessions.session_bests, steadiness, new_bests)."""

import random
import unittest

from smartrow_bridge import sessions


def row(minutes=30, speed=4.0, power=150, every=3.0, curve=None, jitter=0.0, burst=None):
    """Synthetic strokes: steady speed and power, optionally a faster burst (start_s, end_s, speed, power)."""
    rnd = random.Random(1)
    out, t, d = [], 0.0, 0.0
    base = curve or [0, 100, 250, 400, 480, 450, 350, 200, 80]
    while t <= minutes * 60:
        sp, pw = speed, power
        if burst and burst[0] <= t < burst[1]:
            sp, pw = burst[2], burst[3]
        c = [max(0.0, v + rnd.uniform(-jitter, jitter) * 480) for v in base]
        out.append({"t": round(t, 2), "distance_m": round(d), "power_w": pw, "force_n": c})
        t += every
        d += sp * every
    return out


class BestsTest(unittest.TestCase):
    def test_times_and_power(self):
        b = sessions.session_bests(row())
        self.assertAlmostEqual(b["time_s"]["500"], 125.0, delta=1.0)  # 500 m at 4 m/s
        self.assertAlmostEqual(b["time_s"]["5000"], 1250.0, delta=2.0)
        self.assertEqual(b["power_w"]["1200"], 150)

    def test_best_stretch_found_inside_the_row(self):
        b = sessions.session_bests(row(burst=(600, 720, 5.0, 300)))
        self.assertAlmostEqual(b["time_s"]["500"], 102.0, delta=3.0)  # mostly inside the faster 2 minutes
        self.assertEqual(b["power_w"]["60"], 300)

    def test_short_row_has_no_long_bests(self):
        b = sessions.session_bests(row(minutes=4))
        self.assertIn("500", b["time_s"])
        self.assertNotIn("2000", b["time_s"])
        self.assertNotIn("1200", b["power_w"])

    def test_distance_reset_splits(self):
        strokes = row(minutes=5) + [{**s, "t": s["t"] + 400, "distance_m": s["distance_m"]} for s in row(minutes=5)]
        b = sessions.session_bests(strokes)
        self.assertNotIn("2000", b["time_s"])  # never across the reset


class SteadinessTest(unittest.TestCase):
    def test_identical_curves_score_100(self):
        self.assertEqual(sessions.steadiness(row(), 150), 100.0)

    def test_uneven_curves_score_lower(self):
        steady = sessions.steadiness(row(jitter=0.02), 150)
        uneven = sessions.steadiness(row(jitter=0.10), 150)
        self.assertGreater(steady, uneven)
        self.assertLess(uneven, 100)

    def test_only_easy_strokes_and_enough_of_them(self):
        self.assertIsNone(sessions.steadiness(row(), None))
        self.assertIsNone(sessions.steadiness(row(minutes=2), 150))  # under 30 pairs after the first minute
        self.assertIsNone(sessions.steadiness(row(power=300), 150))  # none near the steady power


class NewBestsTest(unittest.TestCase):
    def test_last_row_beats_earlier(self):
        pts = [{"id": "a", "started_at": 1, "bests": {"time_s": {"500": 120.0}, "power_w": {"60": 250}}},
               {"id": "b", "started_at": 2, "bests": {"time_s": {"500": 110.5}, "power_w": {"60": 240}}}]
        self.assertEqual(sessions.new_bests(pts), ["500 m in 1:50.5"])
        over = sessions.overall_bests(pts)
        self.assertEqual(over["time_s"]["500"]["id"], "b")
        self.assertEqual(over["power_w"]["60"]["id"], "a")

    def test_first_row_sets_no_new_best(self):
        self.assertEqual(sessions.new_bests([{"id": "a", "started_at": 1, "bests": {"time_s": {"500": 1}}}]), [])


if __name__ == "__main__":
    unittest.main()

"""coach.early_late: the row's first minutes against its last, at the same power (21 Dec 2026)."""
import unittest

from smartrow_bridge import coach


def curve(peak: float, stall: bool = False) -> tuple:
    up = [peak * (i + 1) / 10 for i in range(10)]
    down = [peak * (1 - (i + 1) / 15) for i in range(14)]
    if stall:  # a flat spot just after the peak, then the fall again
        down[1] = down[2] = down[0]
    return tuple(round(v) for v in up + down)


def row(minutes: float, late_from: float, early=(480, 23.0, 130, False), late=(400, 25.0, 150, True)) -> list:
    log, t = [], 0.0
    while t < minutes * 60:
        peak, spm, hr, stall = late if t >= late_from * 60 else early
        log.append((t, 0, 140.0, spm, hr, 126.0, curve(peak, stall), None) + (0,) * 9)
        t += 60 / spm
    return log


class EarlyLateTest(unittest.TestCase):
    def test_fade_found(self):
        el = coach.early_late(row(60, 40))
        self.assertEqual(el["verdict"], "faded")
        self.assertEqual(set(el["faded"]), {"softer push, higher rate", "stall grew"})
        self.assertLess(el["change"]["push_pct"], -8)
        self.assertAlmostEqual(el["change"]["spm"], 2.0, places=1)
        line = coach.early_late_findings(el)[0]
        self.assertIn("faded late", line)

    def test_held(self):
        steady = (470, 23.0, 135, False)
        el = coach.early_late(row(45, 99, early=steady, late=steady))
        self.assertEqual(el["verdict"], "held")
        self.assertIn("held", coach.early_late_findings(el)[0])

    def test_short_row_skipped(self):
        self.assertIsNone(coach.early_late(row(20, 10)))

    def test_thirty_minute_class_counts(self):
        self.assertIsNotNone(coach.early_late(row(29.9, 20)))


if __name__ == "__main__":
    unittest.main()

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


def logged(rows: list) -> list:
    return rows


class EarlyLateEdgesTest(unittest.TestCase):
    def test_power_not_matched_says_so(self):
        log = row(45, 30)
        log = [(r[0], r[1], 125.0 if r[0] >= 30 * 60 else 140.0) + r[3:] for r in log]
        el = coach.early_late(log)
        self.assertIsNone(el["verdict"])
        line = coach.early_late_findings(el)[0]
        self.assertIn("aren't compared", line)

    def test_stall_only_fade(self):
        el = coach.early_late(row(45, 30, early=(470, 23.0, 135, False), late=(468, 23.0, 135, True)))
        self.assertEqual(el["faded"], ["stall grew"])

    def test_pause_does_not_count_as_rowing(self):
        # 12 min rowed, a 20-min pause, 10 min rowed: 22 min of rowing, under the 28-min gate
        a = row(12, 99)
        b = [(r[0] + 32 * 60,) + r[1:] for r in row(10, 0)]
        self.assertIsNone(coach.early_late(a + b))

    def test_zero_power_and_ragged_curves(self):
        log = row(40, 30)
        log = [(r[0], r[1], 0.0) + r[3:] for r in log]
        self.assertIsNone(coach.early_late(log))
        log = row(40, 30)
        log[200] = log[200][:6] + (log[200][6][:12],) + log[200][7:]
        self.assertIsNotNone(coach.early_late(log))
        log[300] = (log[300][0], 0, None, None) + log[300][4:]
        self.assertIsNotNone(coach.early_late(log))

    def test_efforts_clause_only_with_efforts(self):
        el = coach.early_late(row(60, 40))
        self.assertNotIn("efforts can't", coach.early_late_findings(el, 0)[0])
        self.assertIn("efforts can't", coach.early_late_findings(el, 3)[0])

    def test_handle_drops_the_stall(self):
        el = coach.early_late(row(45, 30, early=(470, 23.0, 135, False), late=(468, 23.0, 135, True)))
        judged = coach.judge_early_late(el, stall=False)
        self.assertEqual(judged["verdict"], "held")
        self.assertNotIn("stall", coach.early_late_findings(judged, stall=False)[0])

    def test_rate_sign(self):
        self.assertEqual(coach._spm(-0.0), "\u00b10.0")
        self.assertEqual(coach._spm(round(-0.04, 1)), "\u00b10.0")
        self.assertEqual(coach._spm(-0.3), "\u22120.3")


class HandleReplayTest(unittest.TestCase):
    def test_handle_record_keeps_a_stall_free_line(self):
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location(
            "coach_replay", Path(__file__).resolve().parent.parent / "tools" / "coach_replay.py")
        cr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cr)
        el = coach.early_late(row(60, 40))
        rec = cr.handle_record({"findings": coach.early_late_findings(el), "early_late": el, "intervals": []})
        lines = [f for f in rec["findings"] if f.startswith("Early against late")]
        self.assertEqual(len(lines), 1)
        self.assertNotIn("stall", lines[0])
        self.assertEqual(rec["early_late"]["faded"], ["softer push, higher rate"])


class ToolsCompileTest(unittest.TestCase):
    def test_tools_compile_on_oldest_python_here(self):
        import shutil
        import subprocess
        from pathlib import Path
        py = next((p for p in ("python3.10", "python3.11") if shutil.which(p)), None)
        if not py:
            self.skipTest("no Python 3.10/3.11 here")
        root = Path(__file__).resolve().parent.parent
        files = [str(p) for p in (root / "tools").glob("*.py")] + [str(p) for p in (root / "smartrow_bridge").rglob("*.py")]
        out = subprocess.run([py, "-m", "py_compile", *files], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)


class IntervalRowTest(unittest.TestCase):
    def test_interval_row_compares_the_easy_rowing(self):
        # 30 min alternating 2 min Easy (110 W) and 2 min efforts (170 W): the median falls between
        log, t = [], 0.0
        while t < 30 * 60:
            hard = int(t // 120) % 2 == 1
            log.append((t, 0, 170.0 if hard else 110.0, 22.0 if hard else 17.0, 130, 126.0,
                        curve(600 if hard else 480), None) + (0,) * 9)
            t += 60 / (22.0 if hard else 17.0)
        el = coach.early_late(log, ref_power=110.0)  # the Easy rowing at each end, not the efforts
        self.assertEqual(el["early"]["power_w"], 110.0)
        self.assertEqual(el["verdict"], "held")
        self.assertEqual(el["ref_power_w"], 110)

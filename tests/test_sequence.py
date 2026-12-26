import ast
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from smartrow_bridge import coach, phases, sequence as sq

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))


def seat_csv(path: Path, strokes, hz=100.0, front=110.0):
    """Seat readings for strokes [(catch_t, legs_t, travel_cm, next_catch_t)]: still at the front,
    straight to the back over the legs, back to the front over the recovery."""
    lines = ["t,cm,strength"]
    t, end = strokes[0][0] - 1.0, strokes[-1][3]
    while t <= end:
        cm = front
        for c, legs, travel, nxt in strokes:
            if c <= t <= legs:
                cm = front - travel * (t - c) / (legs - c)
            elif legs < t < nxt:
                back = min(1.0, (t - legs) / 0.6)  # parked a while, then the slide
                cm = front - travel + travel * max(0.0, (t - legs - 0.6) / (nxt - legs - 0.6)) * back
        lines.append(f"{t:.3f},{round(cm)},900")
        t += 1 / hz
    path.write_text("\n".join(lines) + "\n")


def row(t_catch, legs, finish, length=120, force=None, on=None):
    force = force or [300] * 20 + [0, 0, 0, 0]
    return {"t": finish + 0.4, "power_w": 150, "spm": 20, "length_cm": length, "force_n": force,
            "catch_t": t_catch, "legs_flat_t": legs, "flag_on_t": on if on is not None else t_catch + 0.05,
            "flag_off_t": finish}


class HandleTrackTest(unittest.TestCase):
    def test_constant_force_moves_evenly(self):
        ts, xs = sq.handle_track([200] * 20 + [0] * 4, 116, 10.0, 11.0)
        self.assertAlmostEqual(ts[0], 10.0)
        self.assertAlmostEqual(ts[-1], 11.0)
        self.assertAlmostEqual(xs[-1], 116.0)
        self.assertAlmostEqual(sq.at(ts, xs, 10.5), 58.0, delta=0.5)

    def test_slow_where_force_is_low(self):
        force = [20, 50, 100, 200, 400, 600, 700, 700, 650, 600, 500, 400, 300, 200, 100, 50, 30, 0]
        ts, xs = sq.handle_track(force, 100, 0.0, 1.0)
        self.assertTrue(all(b > a for a, b in zip(ts, ts[1:])))
        self.assertTrue(all(b > a for a, b in zip(xs, xs[1:])))
        # the low-force start takes more than its share of the time
        self.assertLess(sq.at(ts, xs, 0.2), 20)

    def test_lag_and_floor_change_the_shape(self):
        force = [0, 100, 400, 700, 700, 600, 400, 200, 100, 50]
        plain = sq.handle_track(force, 60, 0.0, 1.0)
        lagged = sq.handle_track(force, 60, 0.0, 1.0, lag_cm=20)
        floored = sq.handle_track(force, 60, 0.0, 1.0, floor=0.3)
        self.assertNotAlmostEqual(sq.at(*plain, 0.3), sq.at(*lagged, 0.3), places=1)
        self.assertNotAlmostEqual(sq.at(*plain, 0.3), sq.at(*floored, 0.3), places=1)

    def test_nothing_to_work_with(self):
        self.assertIsNone(sq.handle_track([], 100, 0, 1))
        self.assertIsNone(sq.handle_track([0] * 24, 100, 0, 1))
        self.assertIsNone(sq.handle_track([100] * 24, 0, 0, 1))
        self.assertIsNone(sq.handle_track([100] * 24, 100, 1, 1))
        self.assertIsNone(sq.handle_track([100, 100, 0, 0], 100, 0, 1))  # too few samples

    def test_constants_in_step(self):
        self.assertEqual(sq.SAMPLE_CM, coach.SAMPLE_CM)
        self.assertEqual(sq.DRIVE_END_FRACTION, coach.DRIVE_END_FRACTION)
        self.assertEqual(sq.MIN_SEAT_CM, phases.MIN_TRAVEL_CM)
        self.assertEqual(sq.MAX_GAP_S, phases.MAX_GAP_S)
        self.assertEqual(sq.SMOOTH, phases.SMOOTH)
        f = [0, 30, 200, 500, 400, 300, 100, 20, 10, 0]
        self.assertEqual(sq.drive_end(f), coach.drive_end(f))


class StrokeSequenceTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def seat(self, strokes):
        p = self.dir / "s.seat.csv"
        seat_csv(p, strokes)
        return sq.SeatTrace.from_csv(str(p))

    def test_legs_alone_for_the_first_half(self):
        # constant force: the handle moves evenly; the seat covers half the stroke in half the drive
        seat = self.seat([(10.0, 10.5, 58.0, 13.0)])
        res = sq.stroke_sequence(row(10.0, 10.5, 11.0, length=116), seat, lag_cm=0, end_s=0)
        self.assertAlmostEqual(res["seat_cm"], 58, delta=1.5)
        self.assertAlmostEqual(res["legs_pct"], 50, delta=1.5)
        self.assertAlmostEqual(res["handle_at_legs"], 50, delta=1.5)
        self.assertAlmostEqual(res["early_cm"], 0, delta=2)
        self.assertAlmostEqual(res["style_pct"], 100, delta=5)
        self.assertAlmostEqual(res["body_s"], 0.5, places=3)

    def test_body_and_arms_early(self):
        # the legs take 80 % of the drive but give only 40 % of the handle's travel
        seat = self.seat([(10.0, 10.8, 46.4, 13.0)])
        res = sq.stroke_sequence(row(10.0, 10.8, 11.0, length=116), seat, lag_cm=0, end_s=0)
        self.assertAlmostEqual(res["handle_at_legs"], 80, delta=1.5)
        self.assertAlmostEqual(res["early_cm"], 116 * 0.8 - 46.4, delta=2)
        self.assertLess(res["style_pct"], 60)

    def test_hands_moving_on_after_the_load_ends(self):
        # the drive is timed to the load ending plus END_S: the same stroke reads a little earlier
        seat = self.seat([(10.0, 10.5, 58.0, 13.0)])
        plain = sq.stroke_sequence(row(10.0, 10.5, 11.0, length=116), seat, lag_cm=0, end_s=0)
        later = sq.stroke_sequence(row(10.0, 10.5, 11.0, length=116), seat, lag_cm=0, end_s=0.1)
        self.assertAlmostEqual(later["handle_at_legs"], 100 * 0.5 / 1.1, delta=1.5)
        self.assertLess(later["handle_at_legs"], plain["handle_at_legs"])
        self.assertEqual(later["body_s"], plain["body_s"])  # still to the load ending, as phases.py
        self.assertEqual((sq.LAG_CM, sq.END_S), (80.0, 0.10))  # fitted to the 10 Nov video

    def test_seat_before_load(self):
        seat = self.seat([(10.0, 10.5, 58.0, 13.0)])
        res = sq.stroke_sequence(row(10.0, 10.5, 11.0, length=116, on=10.2), seat)
        self.assertAlmostEqual(res["seat_before_load"], 58 * 0.4, delta=1.5)

    def test_missing_or_unusable(self):
        seat = self.seat([(10.0, 10.5, 58.0, 13.0)])
        r = row(10.0, 10.5, 11.0)
        for key in ("catch_t", "legs_flat_t", "flag_on_t", "flag_off_t", "length_cm", "force_n"):
            self.assertIsNone(sq.stroke_sequence({**r, key: None}, seat), key)
        self.assertIsNone(sq.stroke_sequence({**r, "legs_flat_t": 9.9}, seat))  # legs before the catch
        self.assertIsNone(sq.stroke_sequence(row(30.0, 30.5, 31.0), seat))  # outside the readings
        short = self.seat([(10.0, 10.5, 10.0, 13.0)])
        self.assertIsNone(sq.stroke_sequence(r, short))  # an arms-only drill: no leg drive

    def test_gap_in_the_readings(self):
        p = self.dir / "g.seat.csv"
        seat_csv(p, [(10.0, 10.5, 58.0, 13.0)])
        lines = [ln for ln in p.read_text().splitlines()
                 if not (ln[0].isdigit() and 10.2 < float(ln.split(",")[0]) < 10.4)]
        p.write_text("\n".join(lines) + "\n")
        self.assertIsNone(sq.stroke_sequence(row(10.0, 10.5, 11.0), sq.SeatTrace.from_csv(str(p))))

    def test_bad_lines_are_skipped(self):
        p = self.dir / "b.seat.csv"
        seat_csv(p, [(10.0, 10.5, 58.0, 13.0)])
        p.write_text(p.read_text() + "oops\n12.0,\n,,\n")
        self.assertIsNotNone(sq.stroke_sequence(row(10.0, 10.5, 11.0, length=116), sq.SeatTrace.from_csv(str(p))))

    def test_summarise(self):
        m = sq.summarise([{"seat_cm": 50, "body_s": 0.2, "style_pct": None}, {"seat_cm": 60, "body_s": 0.3}])
        self.assertEqual(m["strokes"], 2)
        self.assertEqual(m["seat_cm"], 55)
        self.assertEqual(m["body_s"], 0.25)
        self.assertIsNone(m["style_pct"])


class SequenceCheckToolTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        strokes = [(10.0 + 3 * i, 10.5 + 3 * i, 58.0, 13.0 + 3 * i) for i in range(12)]
        seat_csv(self.dir / "s.seat.csv", strokes)
        cols = ["t", "power_w", "spm", "length_cm", "force_n", "catch_t", "legs_flat_t", "flag_on_t", "flag_off_t"]
        rows = [row(c, legs, c + 1.0, length=116) for c, legs, _, _ in strokes]
        for i, r in enumerate(rows):
            r["power_w"] = 120 + 10 * i
        (self.dir / "s.strokes.json").write_text(json.dumps({"columns": cols, "rows": [[r[k] for k in cols] for r in rows]}))
        # a video of the same row, 5 s behind the session clock: hands move evenly through each drive
        pose_dir = self.dir / "pose"
        pose_dir.mkdir()
        pose, lines = [], ["t,hands,hips,shoulders,trunk,knee,elbow"]
        for c, legs, _, nxt in strokes:
            vc = c - 5.0
            pose.append({"clip": "IMG_1.MOV", "t": vc, "finish_t": vc + 1.0, "legs_t": legs - 5.0,
                         "session_t": c + 1.4, "hands_at_legs_done": 50.0, "style_pct": 100.0})
        t = strokes[0][0] - 5.0 - 0.5
        while t < strokes[-1][3] - 5.0:
            hands = 300.0
            for c, _, _, nxt in strokes:
                vc, vn = c - 5.0, nxt - 5.0
                if vc <= t <= vc + 1.0:
                    hands = 700 - 400 * (t - vc)
                elif vc + 1.0 < t < vn:
                    hands = 300 + 400 * (t - vc - 1.0) / (vn - vc - 1.0)
            lines.append(f"{t:.4f},{hands:.2f},0,0,0,0,0")
            t += 1 / 30
        (pose_dir / "pose_trace-IMG_1.csv").write_text("\n".join(lines) + "\n")
        (pose_dir / "pose_strokes.json").write_text(json.dumps(pose))
        self.pose_dir = pose_dir

    def run_tool(self, *extra):
        import sequence_check
        out = io.StringIO()
        argv = ["sequence_check.py", str(self.dir / "s.strokes.json"), str(self.dir / "s.seat.csv"), *extra]
        with contextlib.redirect_stdout(out), unittest.mock.patch.object(sys, "argv", argv):
            sequence_check.main()
        return out.getvalue()

    def test_session_only(self):
        text = self.run_tool("--csv", str(self.dir / "out.csv"))
        self.assertIn("12 of 12 strokes worked out", text)
        self.assertIn("easier half", text)
        self.assertIn("0-5 min", text)
        self.assertTrue((self.dir / "out.csv").read_text().startswith("t,power_w"))

    def test_with_video_and_fit(self):
        text = self.run_tool("--pose", str(self.pose_dir), "--fit", "--lag", "0", "--end", "0")
        self.assertIn("12 strokes paired", text)
        self.assertIn("IMG_1.MOV: session time = video time +5.00 s", text)
        self.assertIn("hands done at legs flat: estimate 50%, video 50%", text)
        self.assertIn("Best: lag", text)
        line = next(ln for ln in text.splitlines() if ln.startswith("Through the drives"))
        rms = float(line.split("error ")[1].split("%")[0])
        self.assertLess(rms, 2.0)  # even force, even hands: the estimate matches the video

    def test_runs_on_python_3_10_syntax(self):
        # the Pi runs 3.11; the laptop venv may be older: no 3.12-only syntax
        for f in ("tools/sequence_check.py", "smartrow_bridge/sequence.py"):
            src = (ROOT / f).read_text()
            ast.parse(src, f, feature_version=(3, 10))
        r = subprocess.run([sys.executable, str(ROOT / "tools/sequence_check.py"), "--help"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()

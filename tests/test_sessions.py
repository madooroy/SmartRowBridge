import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import smartrow_bridge.bridge as bridge_mod
from smartrow_bridge import coach, sessions
from smartrow_bridge.protocol import RowingMetrics
from tests.test_coach import FULL, SHORT, Rower


def rowed(*plan):
    """A Rower that has rowed (strokes, watts, curve, length) blocks."""
    r = Rower()
    for n, watts, curve, length in plan:
        r.row(n, watts, curve, length)
    return r




def saturday():
    """Steady rowing with two 1-minute efforts that keep their shape and two 2-minute ones that go short."""
    from tests.test_coach import STEADY
    plan = [(60, 110, STEADY, 115)]
    for curve, n, length in ((FULL, 21, 119), (FULL, 21, 118), (SHORT, 42, 112), (SHORT, 42, 112)):
        plan += [(n, 152, curve, length), (40, 110, STEADY, 115)]
    return rowed(*plan)


class FindingsTest(unittest.TestCase):
    def test_saturday_like_session(self):
        summary = saturday().coach.session_summary()
        self.assertEqual(len(summary["intervals"]), 4)
        text = " ".join(summary["findings"])
        self.assertIn("2 of 4 efforts kept their shape and length (I1 and I2)", text)
        self.assertIn("Strokes were shorter than Easy in I3 and I4", text)
        self.assertNotIn("finish faded", text)  # shorter strokes are not a fading finish
        self.assertIn("were the longer efforts", text)
        self.assertIn("Easy pace held at about 110 W", text)
        self.assertNotIn("-", text.replace("−", ""))  # real minus signs only

    def test_no_intervals(self):
        from tests.test_coach import STEADY
        summary = rowed((100, 110, STEADY, 115)).coach.session_summary()
        self.assertEqual(summary["intervals"], [])
        self.assertIn("No efforts", summary["findings"][0])
        self.assertEqual(summary["strokes"], 100)
        self.assertEqual(summary["avg_power_w"], 110)

    def test_all_good(self):
        self.assertEqual(coach.findings([{"index": 1, "rating": "good", "finish_pct": 1, "duration_s": 60,
                                          "length_delta_cm": 1, "fade_pct": 0}])[0],
                         "The effort kept its shape and length: finish within 5% of your usual at that intensity.")

    def test_faded_finish(self):
        iv = [{"index": 1, "rating": "short", "finish_pct": -15, "duration_s": 120, "length_delta_cm": 0,
               "fade_pct": 0}]
        self.assertTrue(any(f.startswith("The finish faded in I1: \u221215% against your usual at that intensity.")
                            for f in coach.findings(iv)))
        self.assertTrue(any("not that the peak should come later" in f for f in coach.findings(iv)))

    def test_legs_and_fade(self):
        iv = [{"index": 1, "rating": "good", "finish_pct": 8, "duration_s": 120, "length_delta_cm": 0,
               "fade_pct": -9, "legs_late": True, "steady_power_w": 100},
              {"index": 2, "rating": "good", "finish_pct": 0, "duration_s": 60, "length_delta_cm": 0,
               "fade_pct": 0, "legs_late": False, "steady_power_w": 120}]
        text = " ".join(coach.findings(iv))
        self.assertIn("The push came later in the drive than in Easy rowing in I1", text)
        self.assertNotIn("leg drive", text.lower())  # describes the curve, not muscles
        self.assertIn("I1 faded within itself: finish −9%", text)
        self.assertIn("Easy pace went from 100 W to 120 W", text)
        self.assertIn("1 of 2 efforts kept their shape and length (I2)", text)  # late legs don't count as kept


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "sessions"

    def tearDown(self):
        self.tmp.cleanup()

    def recorder(self, r):
        return sessions.SessionRecorder(str(self.dir), r.coach)

    def test_too_short_is_not_saved(self):
        from tests.test_coach import STEADY
        r = rowed((10, 110, STEADY, 115))
        self.assertIsNone(self.recorder(r).update(RowingMetrics(), mono_now=r.t, wall_now=1e9))
        self.assertFalse(self.dir.exists())

    def test_saved_on_interval_and_at_the_end(self):
        r = saturday()
        rec = self.recorder(r)
        wall0 = 1_800_000_000.0
        path = rec.update(RowingMetrics(distance_m=6000, elapsed_s=int(r.t)), mono_now=r.t, wall_now=wall0)
        self.assertIsNotNone(path)
        record = json.loads(path.read_text())
        self.assertFalse(record["complete"])
        self.assertEqual(len(record["intervals"]), 4)
        self.assertEqual(record["distance_m"], 6000)
        self.assertEqual(record["started_at"], round(wall0 - (r.t - r.coach.first_time)))
        self.assertEqual(path.stem, sessions.session_id(record["started_at"]))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)  # the web page runs as another user
        # nothing new: not rewritten
        self.assertIsNone(rec.update(RowingMetrics(), mono_now=r.t + 1, wall_now=wall0 + 1))
        # two minutes without a stroke: the session is over, saved once more as complete
        done = rec.update(RowingMetrics(), mono_now=r.t + sessions.END_AFTER_S + 1,
                          wall_now=wall0 + sessions.END_AFTER_S + 1)
        self.assertTrue(json.loads(done.read_text())["complete"])
        self.assertEqual(done, path)  # same file
        self.assertIsNone(rec.update(RowingMetrics(), mono_now=r.t + 999, wall_now=wall0 + 999))

    def test_close_saves_complete_and_keeps_upload_marks(self):
        r = saturday()
        rec = self.recorder(r)
        wall0 = 1_800_000_000.0
        path = rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=wall0)
        record = json.loads(path.read_text())
        sessions.save(self.dir, {**record, "uploads": {"strava": {"activity_id": 1}}})
        rec.close(RowingMetrics(distance_m=6100))
        record = json.loads(path.read_text())
        self.assertTrue(record["complete"])
        self.assertEqual(record["uploads"], {"strava": {"activity_id": 1}})
        self.assertEqual(record["ended_at"] - record["started_at"], round(r.coach.last_time - r.coach.first_time))
        self.assertIsNone(rec.close(RowingMetrics()))  # once is enough

    def test_finish_by_hand(self):
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        session = rec.finish(RowingMetrics(distance_m=6000))
        record = sessions.read_session(str(self.dir), session)
        self.assertTrue(record["complete"] and record["finished"])
        self.assertTrue(sessions.read_strokes(str(self.dir), session))
        from tests.test_coach import STEADY
        short = rowed((10, 110, STEADY, 115))
        self.assertIsNone(self.recorder(short).finish(RowingMetrics()))  # no session yet: nothing to finish

    def test_drills_are_kept_and_uploaded_but_not_analysed(self):
        from smartrow_bridge import intervals
        r = saturday()
        rec = self.recorder(r)
        wall0 = 1_800_000_000.0
        rec.set_drill(True)  # before it was saved: for the session about to start
        self.assertTrue(rec.drill_on())
        path = rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=wall0)
        record = json.loads(path.read_text())
        self.assertTrue(record["drill"])
        self.assertEqual((record["intervals"], record["findings"]), ([], [sessions.DRILL_TEXT]))
        for gone in ("fresh_easy", "steady_curve", "wbal", "easy_drift"):
            self.assertNotIn(gone, record)
        self.assertTrue(sessions.read_strokes(str(self.dir), record["id"]))  # the strokes are kept
        self.assertIn(sessions.DRILL_TEXT, intervals.full_text(record))
        self.assertNotIn("Easy rowing", intervals.full_text(record))
        self.assertTrue(intervals.activity_name(record).endswith("Row: drills"))
        self.assertEqual(intervals.coach_line(record), "Coach: drills; no force-curve analysis.")
        rec.set_drill(False)  # undone: saved again at once, analysed
        record = json.loads(rec.update(RowingMetrics(distance_m=6000), mono_now=r.t + 1, wall_now=wall0 + 1).read_text())
        self.assertNotIn("drill", record)
        self.assertEqual(len(record["intervals"]), 4)

    def test_marked_as_drills_after_the_fact(self):
        from unittest import mock
        from smartrow_bridge import uploads
        r = saturday()
        path = self.recorder(r).update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        sid = path.stem
        settings = mock.Mock(session_dir=str(self.dir))
        with mock.patch.object(uploads, "_update", return_value=0) as upd:
            self.assertEqual(uploads._drill(settings, sid), 0)
            upd.assert_not_called()  # not uploaded yet: nothing to rewrite
            record = sessions.read_session(str(self.dir), sid)
            self.assertTrue(record["drill"])
            self.assertEqual(record["intervals"], [])
            self.assertEqual(record["distance_m"], 6000)
            sessions.save(self.dir, {**record, "uploads": {"strava": {"activity_id": 7}}})
            uploads._drill(settings, sid)
            upd.assert_called_once_with(settings, sid, None, None)
        self.assertEqual(sessions.read_session(str(self.dir), sid)["uploads"], {"strava": {"activity_id": 7}})

    def test_stroke_rows_carry_drive_times(self):
        r = saturday()
        log = r.coach.stroke_log
        t0 = log[0][0]
        log[0] = log[0][:8] + (0.9, 2.1, t0 - 0.95, t0 - 0.05)  # a pulley stroke with its drive flag and edges
        log[1] = log[1][:7] + (1.12,)            # a handle stroke from an older tuple
        rows = sessions.stroke_rows(r.coach)
        log[2] = log[2][:10] + (t0 + 5.0, t0 + 5.8, t0 + 4.6, t0 + 5.5, t0 + 3.0, t0 + 4.9, t0 + 5.7,
                               112.34, t0 + 5.1)  # with the seat's
        rows = sessions.stroke_rows(r.coach)
        self.assertEqual(sessions.STROKE_COLUMNS[7:], ["drive_s", "flag_drive_s", "flag_recovery_s",
                                                       "flag_on_t", "flag_off_t", "catch_t", "legs_flat_t", "knees_t",
                                                       "flag_on_prev_t", "flag_off_prev_t",
                                                       "seat_peak_v", "seat_peak_t", "order_pct"])
        self.assertEqual(rows[0][7:], [None, 0.9, 2.1, -0.95, -0.05] + [None] * 8)  # s from 1st stroke
        self.assertEqual(rows[1][7:], [1.12] + [None] * 12)
        self.assertEqual(rows[2][10:], [5.0, 5.8, 4.6, 5.5, 3.0, 4.9, 5.7, 112.3, 5.1, None])
        self.assertEqual(len(rows[0]), len(sessions.STROKE_COLUMNS))

    def test_bridge_handles_done_from_the_screen(self):
        from types import SimpleNamespace
        from smartrow_bridge import status
        from smartrow_bridge.bridge import Bridge
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        b = object.__new__(Bridge)
        b.cfg = SimpleNamespace(status_file=str(Path(self.tmp.name) / "status.json"), session_dir=str(self.dir))
        b.recorder, b.coach, b.uploader, b._finish_result = rec, r.coach, None, None
        b.parser = SimpleNamespace(metrics=RowingMetrics(distance_m=6000))
        token = status.send_request(b.cfg.status_file, "finish")
        session = rec._id
        b._handle_request()
        self.assertEqual(b._finish_result, {"token": token, "session": session})
        self.assertTrue(sessions.read_session(str(self.dir), session)["finished"])
        self.assertEqual(r.coach.strokes_total, 0)  # rowing again is a new session
        b._handle_request()  # nothing waiting: nothing happens
        self.assertEqual(b._finish_result["token"], token)

    def test_bridge_handles_done_from_the_web_page(self):
        """The page's requests come in their own file (the web service can't write beside the status)."""
        from types import SimpleNamespace
        from smartrow_bridge import status
        from smartrow_bridge.bridge import Bridge
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        b = object.__new__(Bridge)
        b.cfg = SimpleNamespace(status_file=str(Path(self.tmp.name) / "status.json"), session_dir=str(self.dir))
        b.web_request_file = str(Path(self.tmp.name) / "web-request.json")
        b.recorder, b.coach, b.uploader, b._finish_result = rec, r.coach, None, None
        b.parser = SimpleNamespace(metrics=RowingMetrics(distance_m=6000))
        status.write(b.web_request_file, {"action": "finish", "token": "w1"})
        session = rec._id
        b._handle_request()
        self.assertEqual(b._finish_result, {"token": "w1", "session": session})
        self.assertFalse(Path(b.web_request_file).exists())  # taken once

    def test_bridge_discards_from_the_screen(self):
        from types import SimpleNamespace
        from smartrow_bridge import status
        from smartrow_bridge.bridge import Bridge
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        session = rec._id
        self.assertTrue((self.dir / f"{session}.json").exists())
        b = object.__new__(Bridge)
        b.cfg = SimpleNamespace(status_file=str(Path(self.tmp.name) / "status.json"), session_dir=str(self.dir))
        b.recorder, b.coach, b.uploader, b._finish_result = rec, r.coach, None, None
        b.parser = SimpleNamespace(metrics=RowingMetrics(distance_m=6000))
        token = status.send_request(b.cfg.status_file, "discard")
        b._handle_request()
        self.assertEqual(b._finish_result, {"token": token, "session": session, "action": "discard", "uploaded": []})
        self.assertFalse((self.dir / f"{session}.json").exists())
        self.assertFalse((self.dir / f"{session}.strokes.json").exists())
        self.assertTrue((self.dir / sessions.DISCARDED_DIR / f"{session}.json").exists())  # set aside, restorable
        self.assertEqual(r.coach.strokes_total, 0)
        # Rowing on: a new session, a new file, the discarded one stays gone.
        from tests.test_coach import STEADY
        r.row(40, 110, STEADY, 115)
        path = rec.update(RowingMetrics(distance_m=400), mono_now=r.t, wall_now=1_800_000_900.0)
        self.assertNotEqual(path.stem, session)
        self.assertFalse((self.dir / f"{session}.json").exists())

    def test_discarded_sessions_can_be_brought_back_for_a_week(self):
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        session = rec._id
        (self.dir / f"{session}.seat.csv").write_text("t,cm,strength\n")
        rec.discard()
        bin_dir = self.dir / sessions.DISCARDED_DIR
        self.assertTrue((bin_dir / f"{session}.json").exists())
        self.assertTrue((bin_dir / f"{session}.seat.csv").exists())
        self.assertIsNone(sessions.read_session(str(self.dir), session))  # not listed, not uploaded
        self.assertNotIn(session, [x["id"] for x in sessions.list_sessions(str(self.dir))])
        self.assertTrue(sessions.restore_discarded(str(self.dir), session))
        self.assertIsNotNone(sessions.read_session(str(self.dir), session))
        self.assertTrue((self.dir / f"{session}.strokes.json").exists())
        self.assertFalse(sessions.restore_discarded(str(self.dir), session))  # already back
        self.assertFalse(sessions.restore_discarded(str(self.dir), "../etc"))
        # older than a week: gone for good the next time something is discarded
        sessions.discard_files(str(self.dir), session, now=1_000.0)
        sessions.discard_files(str(self.dir), "2026-12-26T0700", now=1_000.0 + 8 * 86400)
        self.assertFalse((bin_dir / f"{session}.json").exists())

    def test_discard_falls_back_to_deleting(self):
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        session = rec._id
        (self.dir / sessions.DISCARDED_DIR).write_text("not a folder")  # the move can't happen
        with self.assertLogs("smartrow_bridge.sessions", "WARNING"):
            rec.discard()
        self.assertFalse((self.dir / f"{session}.json").exists())

    def test_two_sessions_in_one_minute_both_kept(self):
        from tests.test_coach import STEADY
        r = saturday()
        rec = self.recorder(r)
        wall0 = 1_800_000_000.0
        first = rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=wall0)
        # Done, then rowing on at once: a new session whose first stroke falls in the same minute
        r.coach.reset()
        r.row(40, 110, STEADY, 115)
        with mock.patch.object(sessions, "session_id", lambda t: first.stem):  # same minute for sure
            second = rec.update(RowingMetrics(distance_m=400), mono_now=r.t, wall_now=wall0 + 20)
        self.assertNotEqual(second.stem, first.stem)
        self.assertTrue(second.stem.startswith(first.stem))
        self.assertEqual(len(second.stem), len(first.stem) + 2)  # minute and second
        self.assertTrue(sessions.ID_PATTERN.match(second.stem))
        self.assertTrue(first.exists() and second.exists())
        # the same session saved again keeps its own id
        self.assertEqual(sessions.free_session_id(self.dir, json.loads(first.read_text())["started_at"]), first.stem)

    def test_upload_marks_survive_the_recorder_writing_at_the_same_time(self):
        import threading
        from smartrow_bridge import uploads
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        record = sessions.read_session(str(self.dir), rec._id)
        stop = threading.Event()

        def recorder_keeps_writing():
            n = 0
            while not stop.is_set():
                rec._written = None  # force a rewrite
                rec.update(RowingMetrics(distance_m=6000 + n), mono_now=r.t, wall_now=1_800_000_000.0 + n)
                n += 1

        t = threading.Thread(target=recorder_keeps_writing)
        t.start()
        try:
            for i in range(40):
                uploads.record_sent(str(self.dir), record, f"dest{i}", {"activity_id": i})
        finally:
            stop.set()
            t.join()
        marks = sessions.read_session(str(self.dir), rec._id)["uploads"]
        self.assertEqual(sorted(marks), sorted(f"dest{i}" for i in range(40)))

    def _late_bridge(self, r, rec):
        from types import SimpleNamespace
        from smartrow_bridge.bridge import Bridge
        b = object.__new__(Bridge)
        b.cfg = SimpleNamespace(status_file=str(Path(self.tmp.name) / "status.json"), session_dir=str(self.dir))
        b.recorder, b.coach, b.uploader, b._finish_result = rec, r.coach, None, None
        b.parser = SimpleNamespace(metrics=RowingMetrics(distance_m=6000))
        b._spawn_thread = lambda fn, *args: fn(*args)  # (no event loop here)
        return b

    def _ask(self, b, **request):
        from smartrow_bridge import status
        status.write(status.request_path(b.cfg.status_file), {"token": "t", **request})
        b._handle_request()
        return b._finish_result

    def test_the_row_just_saved_by_done_can_still_be_discarded_from_the_page(self):
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        b = self._late_bridge(r, rec)
        session = self._ask(b, action="finish")["session"]
        saved = b._saved_status()
        self.assertEqual((saved["session"], saved["how"], saved["drill"]), (session, "done", False))
        self.assertGreater(saved["left_s"], 0)  # nothing to upload to here: the 5 minutes run from now
        self.assertEqual(self._ask(b, action="saved_discard", session="2020-01-01T0000")["session"], None)  # another row
        self.assertTrue((self.dir / f"{session}.json").exists())
        self.assertEqual(self._ask(b, action="saved_discard", session=session),
                         {"token": "t", "action": "discard", "session": session, "uploaded": [], "after": True})
        self.assertTrue((self.dir / sessions.DISCARDED_DIR / f"{session}.json").exists())
        self.assertIsNone(b._saved_status())
        self.assertIsNone(b._saved_status())  # and it doesn't come back

    def test_the_row_saved_by_itself_shows_and_can_be_marked_as_drills(self):
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t + sessions.END_AFTER_S + 1, wall_now=1_800_000_000.0)
        b = self._late_bridge(r, rec)
        session = rec.saved_id()
        self.assertEqual(b._saved_status()["how"], "auto")  # (the coach hasn't started over: no stroke since)
        self.assertEqual(self._ask(b, action="saved_drill", session=session),
                         {"token": "t", "action": "drill", "drill": True, "session": session, "after": True})
        record = sessions.read_session(str(self.dir), session)
        self.assertTrue(record["drill"])
        self.assertEqual(record["intervals"], [])
        self.assertTrue(b._saved_status()["drill"])
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t + 999, wall_now=1_800_000_999.0)
        self.assertTrue(sessions.read_session(str(self.dir), session)["drill"])  # not written back over

    def test_after_its_five_minutes_the_box_stays_but_offers_nothing(self):
        from unittest import mock
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        b = self._late_bridge(r, rec)
        session = self._ask(b, action="finish")["session"]
        b._saved_status()
        later = time.time() + bridge_mod.SAVED_SHOW_S + 5
        with mock.patch("smartrow_bridge.bridge.time.time", return_value=later):
            for _ in range(3):  # the same row, still "done", every second
                saved = b._saved_status()
                self.assertEqual((saved["session"], saved["how"], saved["left_s"]), (session, "done", 0))
            self.assertIsNone(self._ask(b, action="saved_discard", session=session)["session"])
        self.assertTrue((self.dir / f"{session}.json").exists())

    def test_the_pis_buttons_after_done_act_on_the_next_row_not_the_saved_one(self):
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        b = self._late_bridge(r, rec)
        session = self._ask(b, action="finish")["session"]
        self._ask(b, action="drill", on=True)  # B held on the Pi: the row about to start is drills
        self.assertFalse(sessions.read_session(str(self.dir), session).get("drill"))
        self.assertTrue(rec.drill_on())
        r.row(3, 120)  # a few pulls, then X held: nothing saved yet to discard
        self.assertIsNone(self._ask(b, action="discard")["session"])
        self.assertTrue((self.dir / f"{session}.json").exists())

    def test_a_row_resumed_after_it_saved_itself_gets_the_box_again(self):
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t + sessions.END_AFTER_S + 1, wall_now=1_800_000_000.0)
        b = self._late_bridge(r, rec)
        session = rec.saved_id()
        self.assertIsNotNone(b._saved_status())
        r.row(5, 120)  # rowing on within 5 minutes: the same row
        rec.update(RowingMetrics(distance_m=6100), mono_now=r.t, wall_now=1_800_000_300.0)
        self.assertIsNone(b._saved_status())
        rec.update(RowingMetrics(distance_m=6100), mono_now=r.t + sessions.END_AFTER_S + 1, wall_now=1_800_000_500.0)
        self.assertEqual(b._saved_status()["session"], session)  # stopped again: the box again

    def test_a_live_drills_mark_follows_the_pi_and_can_be_undone_from_the_box(self):
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        rec.set_drill(True)  # B held on the Pi while rowing
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t + sessions.END_AFTER_S + 1, wall_now=1_800_000_200.0)
        b = self._late_bridge(r, rec)
        saved = b._saved_status()
        self.assertTrue(saved["drill"] and saved["undrill"])  # nothing sent yet, coach not started over
        self._ask(b, action="drill", on=False)  # the box's Not drills (the live request)
        self.assertFalse(b._saved_status()["drill"])

    def test_y_after_the_window_doesnt_open_it_again(self):
        from unittest import mock
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t + sessions.END_AFTER_S + 1, wall_now=1_800_000_000.0)
        b = self._late_bridge(r, rec)
        b._saved_status()
        with mock.patch("smartrow_bridge.bridge.time.time", return_value=time.time() + bridge_mod.SAVED_SHOW_S + 5):
            self.assertEqual(b._saved_status()["left_s"], 0)
            self._ask(b, action="finish")  # Y on the Pi
            self.assertEqual(b._saved_status()["left_s"], 0)

    def test_uploads_stuck_still_close_the_window_in_the_end(self):
        from types import SimpleNamespace
        from unittest import mock
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t + sessions.END_AFTER_S + 1, wall_now=1_800_000_000.0)
        b = self._late_bridge(r, rec)
        session = rec.saved_id()
        b.uploader = SimpleNamespace(snapshot=lambda: {"configured": ["Strava"],
                                                        "latest": {"id": session, "dests": {"Strava": "retrying"}}},
                                     sending_session=lambda: (None, None), check_now=lambda t: None)
        self.assertIsNone(b._saved_status()["left_s"])  # waiting: open, no countdown
        t0 = time.time()
        with mock.patch("smartrow_bridge.bridge.time.time", return_value=t0 + bridge_mod.SAVED_MAX_S - bridge_mod.SAVED_SHOW_S + 1):
            self.assertEqual(b._saved_status()["left_s"], bridge_mod.SAVED_SHOW_S)  # the last 5 minutes
        with mock.patch("smartrow_bridge.bridge.time.time", return_value=t0 + bridge_mod.SAVED_MAX_S + 60):
            self.assertEqual(b._saved_status()["left_s"], 0)
            self.assertIsNone(self._ask(b, action="saved_discard", session=session)["session"])

    def test_rowing_again_puts_the_saved_row_behind_you(self):
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        b = self._late_bridge(r, rec)
        self._ask(b, action="finish")
        self.assertIsNotNone(b._saved_status())
        r.row(3, 120)
        for _ in range(3):
            self.assertIsNone(b._saved_status())  # and it doesn't come back next second

    def test_discard_while_its_upload_is_in_flight_says_where_the_copy_is(self):
        from types import SimpleNamespace
        from smartrow_bridge import status
        from smartrow_bridge.bridge import Bridge
        r = saturday()
        rec = self.recorder(r)
        rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        session = rec._id
        b = object.__new__(Bridge)
        b.cfg = SimpleNamespace(status_file=str(Path(self.tmp.name) / "status.json"), session_dir=str(self.dir))
        b.recorder, b.coach, b._finish_result = rec, r.coach, None
        b.uploader = SimpleNamespace(sending_session=lambda: (session, "strava"), check_now=lambda t: None)
        b.parser = SimpleNamespace(metrics=RowingMetrics(distance_m=6000))
        status.send_request(b.cfg.status_file, "discard")
        b._handle_request()
        self.assertEqual(b._finish_result["uploaded"], ["strava"])  # the screen: "Already on Strava: delete it there"

    def test_clock_set_mid_session_keeps_the_file(self):
        r = saturday()
        rec = self.recorder(r)
        first = rec.update(RowingMetrics(), mono_now=r.t, wall_now=1_000_000_000.0)  # clock not yet set
        later = rec.update(RowingMetrics(), mono_now=r.t + sessions.END_AFTER_S + 1,
                           wall_now=1_800_000_000.0 + sessions.END_AFTER_S + 1)  # the network set it
        self.assertEqual(first, later)
        record = json.loads(later.read_text())
        self.assertEqual(record["started_at"], round(1_800_000_000.0 - (r.t - r.coach.first_time)))

    def test_distance_offset(self):
        self.assertEqual(sessions.distance_offset([]), 0)
        self.assertEqual(sessions.distance_offset([9, 18, 27]), 0)
        self.assertEqual(sessions.distance_offset([5009, 5018, 5027]), 5000)

    def test_new_session_new_file_and_listing(self):
        r = saturday()
        rec = self.recorder(r)
        first = rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
        r.count = 0  # the SmartRow app starts a new session
        from tests.test_coach import STEADY
        r.row(80, 110, STEADY, 115)
        second = rec.update(RowingMetrics(distance_m=900), mono_now=r.t, wall_now=1_800_090_000.0)
        self.assertNotEqual(first, second)
        listing = sessions.list_sessions(str(self.dir))
        self.assertEqual([x["id"] for x in listing], [second.stem, first.stem])  # newest first
        self.assertEqual((listing[1]["intervals"], listing[1]["short"]), (4, 0))  # shorter, not faded
        self.assertEqual(sessions.read_session(str(self.dir), first.stem)["distance_m"], 6000)

    def test_read_rejects_odd_ids(self):
        self.dir.mkdir(parents=True)
        (self.dir / "notes.json").write_text("{}")
        for bad in ("../../etc/passwd", "notes", "2026-10-27T0702/../x", ""):
            self.assertIsNone(sessions.read_session(str(self.dir), bad))
        self.assertEqual(sessions.list_sessions(str(self.dir)), [])

    def test_keeps_only_the_newest(self):
        r = saturday()
        record = sessions.build_record(r.coach, 1_800_000_000.0, 1_800_000_100.0, True, 0, 0)
        for k in range(sessions.KEEP + 5):
            sessions.save(self.dir, {**record, "id": f"2026-01-01T{k:04d}"})
        names = sorted(p.stem for p in self.dir.glob("*.json"))
        self.assertEqual(len(names), sessions.KEEP)
        self.assertEqual(names[0], "2026-01-01T0005")

    def test_unwritable_directory_warns_once(self):
        blocker = Path(self.tmp.name) / "a_file"
        blocker.write_text("x")
        r = saturday()
        rec = sessions.SessionRecorder(str(blocker / "sessions"), r.coach)
        with self.assertLogs("smartrow_bridge.sessions", "WARNING") as logs:
            self.assertIsNone(rec.update(RowingMetrics(), mono_now=r.t, wall_now=1e9))
            self.assertIsNone(rec.update(RowingMetrics(), mono_now=r.t, wall_now=1e9 + 400))
        self.assertEqual(len(logs.output), 1)


if __name__ == "__main__":
    unittest.main()


class ProgressTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.now = 1_800_000_000.0

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, days_ago, steady_w, per_beat=None, finish_long=None, complete=True, rowing_s=1800):
        r = saturday()
        started = self.now - days_ago * 86400
        record = sessions.build_record(r.coach, started, started + rowing_s, complete, 6000, rowing_s)
        record.update(steady_power_w=steady_w, rowing_s=rowing_s)
        if per_beat is not None:
            record["heart_rate"] = {"avg": 120, "max": 150, "watts_per_beat": per_beat, "drift_pct": 2.0}
        if finish_long is not None:
            for i in record["intervals"]:
                if i["duration_s"] >= sessions.LONG_EFFORT_S:
                    i["finish_pct"] = finish_long
        sessions.save(self.dir, record)

    def test_trends_and_weeks(self):
        self.add(40, 95, 0.82, -16)
        self.add(30, 98, 0.85, -14)
        self.add(20, 102, 0.88, -10)
        self.add(10, 106, 0.90, -7)
        self.add(3, 110, 0.93, -4)
        self.add(1, 110, complete=False)  # still being rowed: left out
        self.add(2, 110, rowing_s=120)  # two minutes: left out
        p = sessions.progress(str(self.dir), weeks=12, now=self.now)
        self.assertEqual(len(p["sessions"]), 5)
        self.assertEqual(sum(w["sessions"] for w in p["by_week"]), 5)
        text = " ".join(p["findings"])
        self.assertIn("5 sessions and 30 km in the last 12 weeks", text)
        self.assertIn("(0.9 a week)", text)  # over the ~5.7 weeks since the first, not 12
        self.assertIn("Steady power went from about 95 W to 110 W (+16%)", text)
        self.assertIn("Watts per heartbeat at steady pace rose from 0.82 to 0.93", text)
        self.assertIn("Finish in longer efforts improved from −16% to −4%", text)
        self.assertNotIn("-", text.replace("−", "").replace("1:30", ""))
        recent = sessions.progress(str(self.dir), weeks=2, now=self.now)
        self.assertEqual(len(recent["sessions"]), 2)  # 10 and 3 days ago

    def test_one_session_and_none(self):
        self.assertEqual(sessions.progress(str(self.dir), weeks=4, now=self.now)["findings"],
                         ["No saved sessions in this period yet."])
        self.add(3, 110, finish_long=-15)
        p = sessions.progress(str(self.dir), weeks=4, now=self.now)
        self.assertEqual(len(p["findings"]), 1)  # nothing to compare yet
        point = p["sessions"][0]
        self.assertEqual(point["finish_long"], -15)
        self.assertEqual(point["intervals"], 4)

    def test_empty_weeks_show_as_zero(self):
        self.add(30, 100)
        self.add(2, 110)
        weeks = sessions.progress(str(self.dir), weeks=12, now=self.now)["by_week"]
        self.assertGreaterEqual(len(weeks), 4)  # every week from the first row to this one
        self.assertEqual(sum(1 for w in weeks if w["sessions"]), 2)
        self.assertTrue(all(w["distance_m"] == 0 for w in weeks if not w["sessions"]))

    def test_brief_and_misread_rows_left_out_of_trends(self):
        self.add(30, 95, 0.82)
        self.add(20, 200, 1.60, rowing_s=300)  # a five-minute test: in the list, not in the trend
        self.add(3, 110, 0.93)
        p = sessions.progress(str(self.dir), weeks=12, now=self.now)
        self.assertEqual(len(p["sessions"]), 3)
        self.assertTrue(p["sessions"][1]["brief"])
        text = " ".join(p["findings"])
        self.assertIn("Steady power went from about 95 W to 110 W", text)
        self.assertIn("rose from 0.82 to 0.93", text)
        odd = sessions.session_point({"rowing_s": 1800, "steady_power_w": 150, "intervals": [
            {"duration_s": 60, "power_w": 140, "rating": "good", "finish_pct": 0}]})
        self.assertTrue(odd["steady_odd"])  # steady above its own efforts: mis-read
        self.assertFalse(sessions.in_trend(odd, "steady_power_w"))
        self.assertTrue(sessions.in_trend(odd, "finish_long"))

    def test_fatigue_reading(self):
        self.add(10, 110, 0.95)
        self.add(3, 110, 0.85)
        text = " ".join(sessions.progress(str(self.dir), weeks=4, now=self.now)["findings"])
        self.assertIn("fell from 0.95 to 0.85", text)
        self.assertIn("Steady power held at about 110 W", text)


class EasyStrokeProgressTest(unittest.TestCase):
    def test_fresh_easy_stroke_in_progress(self):
        from smartrow_bridge import sessions
        from tests.test_coach import STEADY
        base = {"rowing_s": 1200, "distance_m": 5000, "intervals": [], "steady_power_w": 100}
        old = sessions.session_point({**base, "fresh_easy": {"curve": STEADY, "back_share": 0.45, "length_cm": 112.0}})
        new = sessions.session_point({**base, "fresh_easy": {"curve": STEADY, "back_share": 0.42, "length_cm": 118.0,
                                                             "measured_length_cm": 123.0}})
        none = sessions.session_point(base)
        self.assertEqual((old["easy_length_cm"], old["easy_back_pct"]), (112.0, 45.0))
        self.assertEqual(new["easy_length_cm"], 123.0)  # what was rowed, not the length the coach kept
        self.assertIsNone(none["easy_length_cm"])
        pts = [{**old, "started_at": 0}, {**new, "started_at": 86400}]
        text = " ".join(sessions.progress_findings(pts, None, now=2 * 86400))
        self.assertIn("Your Easy stroke: strokes 112 to 123 cm and force in the back half of the drive 45.0% to 42.0%",
                      text)


class UsualStallTest(unittest.TestCase):
    def test_middle_half_of_recent_efforts(self):
        import tempfile, time
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            for k, pcts in enumerate(([10, 12, 14], [16, 18, 30], [5])):
                sid = time.strftime("%Y-%m-%dT%H%M", time.localtime(now - (3 - k) * 3600))
                (Path(d) / f"{sid}.json").write_text(json.dumps({
                    "id": sid, "started_at": now - (3 - k) * 3600,
                    "intervals": [{"strokes": 30, "stall_pct": p} for p in pcts] + [{"strokes": 8, "stall_pct": 90}]}))
            lo, hi = sessions.usual_stall(d, now)
        self.assertLess(lo, hi)
        self.assertTrue(8 <= lo <= 12 and 16 <= hi <= 20, (lo, hi))  # short efforts (8 strokes) left out

    def test_none_without_enough_efforts(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(sessions.usual_stall(d))


class ReferenceCacheTest(unittest.TestCase):
    def test_read_ahead_used_while_nothing_changed(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = tmp.name
        calls = []
        real = sessions.latest_fresh_easy

        def counting(*a, **kw):
            calls.append(1)
            return real(*a, **kw)

        with mock.patch.object(sessions, "latest_fresh_easy", counting):
            cache = sessions.ReferenceCache(d, 30)
            self.assertIsNone(cache.get())  # nothing saved: read once
            self.assertIsNone(cache.get())  # nothing changed: the copy
            self.assertEqual(len(calls), 1)
            sessions.save(d, {"id": "2026-12-26T0700", "started_at": 1.0})
            cache.get()  # a session saved since: read again
            self.assertEqual(len(calls), 2)
            cache.refresh()  # read ahead (the bridge does this in a thread once rowing has stopped)
            cache.get()
            self.assertEqual(len(calls), 3)


    def test_a_cached_reference_still_expires(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = tmp.name
        now = time.time()
        sessions.save(d, {"id": "2026-11-26T0700", "started_at": now - 29.5 * 86400,
                          "fresh_easy": {"curve": [100] * 24, "power_w": 110}})
        cache = sessions.ReferenceCache(d, 30)
        self.assertEqual(cache.get()["session"], "2026-11-26T0700")
        self.assertFalse(cache.stale())
        with mock.patch.object(sessions.time, "time", return_value=now + 86400):  # a day later, no row
            self.assertTrue(cache.stale())
            self.assertIsNone(cache.get())  # too old now, as the uncached read says
        sessions.save(d, {"id": "2026-11-27T0700", "started_at": now})
        self.assertTrue(cache.stale())  # a session saved since
        cache.refresh()
        self.assertFalse(cache.stale())
        older = os.path.join(d, "2026-11-26T0700.json")
        os.utime(older, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))  # an older session edited (--drill)
        self.assertTrue(cache.stale())


class CoachFtpTest(unittest.TestCase):
    def test_an_ftp_arriving_mid_row_waits_for_the_next_session(self):
        from tests.test_coach import STEADY
        r = Rower()
        self.assertTrue(r.coach.set_ftp(200))  # before the first stroke: at once
        self.assertEqual(r.coach.ftp, 200)
        r.row(30, 110, STEADY, 115)
        w_before = r.coach.w_prime
        self.assertFalse(r.coach.set_ftp(180, 12000))  # mid-row: kept
        self.assertEqual((r.coach.ftp, r.coach.w_prime), (200, w_before))
        r.coach.reset()  # the next session
        self.assertEqual((r.coach.ftp, r.coach.w_prime), (180, 12000))

    def test_a_first_ftp_mid_row_is_used_at_once(self):
        """The network came up after rowing began: with no FTP yet, the first one counts now."""
        from tests.test_coach import STEADY
        r = Rower()
        r.row(30, 110, STEADY, 115)
        self.assertIsNone(r.coach.ftp)
        self.assertTrue(r.coach.set_ftp(200, 15000))
        self.assertEqual((r.coach.ftp, r.coach.w_prime), (200, 15000))


class ForcePointsTest(unittest.TestCase):
    def test_kleshnev_points(self):
        curve = [0, 100, 300, 500, 600, 640, 600, 500, 400, 300, 200, 100] + [0] * 12
        fp = coach.force_points(curve)
        self.assertEqual(fp, {"a30": 13.3, "a70": 24.9, "d70": 31.6, "d30": 8.4})
        self.assertIsNone(coach.force_points([]))
        self.assertIsNone(coach.force_points([0] * 24))
        self.assertIsNone(coach.force_points([300] * 24))  # cut off: the end of the drive is missing
        # a quicker build reaches 70 % sooner
        quick = [0, 400, 600, 640, 620, 600, 560, 500, 400, 300, 200, 100] + [0] * 12
        self.assertLess(coach.force_points(quick)["a70"], fp["a70"])

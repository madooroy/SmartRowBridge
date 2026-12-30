import csv
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from smartrow_bridge import status
from smartrow_bridge.protocol import RowingMetrics
from smartrow_bridge.web.__main__ import PAGE, serve, status_payload
from tests.test_coach import FULL, STEADY

ROOT = Path(__file__).resolve().parent.parent


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "status.json")
        self.sessions = Path(self.tmp.name) / "sessions"
        self.request_file = str(Path(self.tmp.name) / "web" / "request.json")
        Path(self.request_file).parent.mkdir()
        self.server = serve(0, self.path, host="127.0.0.1", session_dir=str(self.sessions),
                            request_file=self.request_file)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def get(self, route, method="GET"):
        with urllib.request.urlopen(urllib.request.Request(self.base + route, method=method), timeout=5) as r:
            return r.status, r.headers, r.read()

    def post(self, route, origin=True):
        headers = {"Origin": self.base} if origin else {}
        req = urllib.request.Request(self.base + route, method="POST", data=b"", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_end_row_requests_go_to_the_bridge(self):
        """Done, Drills and Discard from the page: written where the screen's buttons write them."""
        status.write(self.path, status.build(status.CONNECTED, "SmartRow", True, False, None, "PiRower",
                                             RowingMetrics(), rowing=False))
        for route, action in (("/session/finish", "finish"), ("/session/discard", "discard"),
                              ("/session/drill", "drill"), ("/session/drill?on=0", "drill")):
            code, body = self.post(route)
            self.assertEqual(code, 202, route)
            req = status.take_file(self.request_file)
            self.assertEqual(req["action"], action)
            self.assertEqual(req["token"], json.loads(body)["token"])
            if action == "drill":
                self.assertEqual(req["on"], route.endswith("drill"))

    def test_the_saved_rows_requests_name_the_row(self):
        status.write(self.path, status.build(status.CONNECTED, "SmartRow", True, False, None, "PiRower",
                                             RowingMetrics(), rowing=False))
        for route, action in (("/session/saved-drill", "saved_drill"), ("/session/saved-discard", "saved_discard")):
            code, _ = self.post(route + "?session=2026-12-29T2001")
            self.assertEqual(code, 202, route)
            req = status.take_file(self.request_file)
            self.assertEqual((req["action"], req["session"]), (action, "2026-12-29T2001"))
            for bad in ("", "?session=../etc", "?session=2026-12-29T2001;x"):
                self.assertEqual(self.post(route + bad)[0], 400, route + bad)
            self.assertIsNone(status.take_file(self.request_file))

    def test_end_row_refused_from_elsewhere_or_while_rowing(self):
        status.write(self.path, status.build(status.CONNECTED, "SmartRow", True, False, None, "PiRower",
                                             RowingMetrics(power_w=120, stroke_rate_spm=20), rowing=True))
        self.assertEqual(self.post("/session/finish", origin=False)[0], 403)
        self.assertEqual(self.post("/session/finish")[0], 409)
        self.assertIsNone(status.take_file(self.request_file))
        self.assertEqual(self.post("/session/nothing")[0], 404)
        req = urllib.request.Request(self.base + "/session/finish", method="POST", data=b"",
                                     headers={"Origin": "http://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(e.exception.code, 403)

    def test_end_row_refused_when_the_bridge_is_not_running(self):
        self.assertEqual(self.post("/session/finish")[0], 503)  # no status file at all
        self.assertIsNone(status.take_file(self.request_file))

    def test_own_host(self):
        from smartrow_bridge.web.__main__ import own_host
        for h in ("192.168.100.106:8080", "127.0.0.1", "[::1]:8080", "pirower.local:8080", "localhost:8080"):
            self.assertTrue(own_host(h), h)
        for h in ("evil.example:8080", "pirower.attacker.com", ""):
            self.assertFalse(own_host(h), h)

    def test_page(self):
        code, headers, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn(b"STRONGER FINISH", body)
        self.assertIn(b"requestFullscreen", body)  # the Full screen button
        self.assertEqual(body, PAGE.read_bytes())

    def test_status_with_age(self):
        st = status.build(status.CONNECTED, "SmartRow-07", True, False, "SmartRow", "PiRower", RowingMetrics(),
                          rowing=False, now=1000.0)
        status.write(self.path, st)
        payload = status_payload(self.path, now=1003.5)
        self.assertEqual(payload["age_s"], 3.5)
        self.assertEqual(payload["pulley"], "SmartRow-07")
        code, _, body = self.get("/status.json")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["stage"], "connected")

    def test_saved_sessions(self):
        _, _, body = self.get("/sessions.json")
        self.assertEqual(json.loads(body), [])  # nothing saved yet (no directory either)
        import tools.coach_replay as replay_tool
        export = Path(self.tmp.name) / "session.csv"
        write_export(export)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(replay_tool.main(["--save", str(self.sessions), str(export)]), 0)
        _, _, body = self.get("/sessions.json")
        listing = json.loads(body)
        self.assertEqual(len(listing), 1)
        self.assertEqual((listing[0]["intervals"], listing[0]["distance_m"], listing[0]["complete"]),
                         (1, 1010, True))
        code, _, body = self.get(f"/session/{listing[0]['id']}.json")
        record = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual(record["intervals"][0]["power_w"], 152)
        self.assertEqual(len(record["intervals"][0]["curve"]), 24)
        self.assertTrue(record["findings"])
        _, _, body = self.get("/progress.json?weeks=520")
        progress = json.loads(body)
        self.assertEqual(progress["weeks"], 520)
        self.assertEqual(len(progress["sessions"]), 0)  # under 5 minutes: not a progress point
        _, _, body = self.get("/progress.json?weeks=abc")
        self.assertIsNone(json.loads(body)["weeks"])  # odd values: all sessions
        code, _, body = self.get(f"/strokes/{listing[0]['id']}.json")  # for the photo cards
        strokes = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual(len(strokes), 101)
        self.assertEqual(len(strokes[0]["force_n"]), 24)
        self.assertIn(b'id="toPhotos"', self.get("/")[2])
        for bad in ("/session/2026-01-01T0000.json", "/session/..%2Fstatus.json", "/session/x.json",
                    "/strokes/2026-01-01T0000.json", "/strokes/..%2Fstatus.json"):
            with self.assertRaises(urllib.error.HTTPError) as err:
                self.get(bad)
            self.assertEqual(err.exception.code, 404)

    def test_status_when_bridge_is_not_writing(self):
        self.assertEqual(status_payload(self.path), {"stage": None, "age_s": None})
        _, _, body = self.get("/status.json")
        self.assertEqual(json.loads(body), {"stage": None, "age_s": None})

    def test_app_files(self):
        code, headers, body = self.get("/sw.js")
        self.assertEqual((code, headers["Content-Type"]), (200, "text/javascript; charset=utf-8"))
        self.assertIn(b"fetch(event.request)", body)
        _, _, body = self.get("/manifest.webmanifest")
        icons = json.loads(body)["icons"]
        self.assertEqual({i["sizes"] for i in icons}, {"192x192", "512x512"})
        for icon in icons:
            code, headers, png = self.get(icon["src"])
            self.assertEqual((code, headers["Content-Type"], png[:4]), (200, "image/png", b"\x89PNG"))

    def test_manifest_head_and_unknown(self):
        code, headers, _ = self.get("/manifest.webmanifest")
        self.assertEqual((code, headers["Content-Type"]), (200, "application/manifest+json"))
        code, headers, body = self.get("/", method="HEAD")
        self.assertEqual((code, body), (200, b""))
        self.assertGreater(int(headers["Content-Length"]), 1000)
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.get("/../../etc/passwd")
        self.assertEqual(err.exception.code, 404)

    def test_page_uses_the_screen_bands(self):
        """The page repeats the screen's finish bands and cue words; keep them in step."""
        try:
            from smartrow_bridge.display import screens
        except ImportError:  # Pillow is only installed with the optional screen
            self.skipTest("Pillow not installed")
        page = PAGE.read_text()
        self.assertIn(f"GOOD_PCT = {screens.GOOD_FINISH_PCT}, OK_PCT = {screens.OK_FINISH_PCT}", page)
        self.assertIn(f"METER_MIN = {screens.METER_MIN_PCT}, METER_MAX = {screens.METER_MAX_PCT}", page)
        for text, _ in screens.CUES.values():
            self.assertIn(f'"{text}"', page)


def write_export(path: Path, pause_s: float = 0.0) -> None:
    """A SmartRow-app-style CSV: 60 steady strokes, a 1-minute effort, 20 steady strokes (then, with
    pause_s, the same again after a pause that long)."""
    fields = ["Stroke (#)", "Second (#)", "Timestamp (UTC)", "Distance (m)", "Work (J)", "Actual power (W)",
              "Stroke rate (SPM)", "Stroke length (cm)"] + [f"#{i} (N)" for i in range(25)]
    rows, t = [], 0.0
    plan = [(60, 110, STEADY, 115), (21, 152, FULL, 119), (20, 110, STEADY, 115)]
    if pause_s:
        plan = plan + [(0, 0, STEADY, 0)] + plan  # the marker: a pause
    start = datetime(2026, 10, 27, 11, 2, 0, tzinfo=timezone.utc)
    for n, watts, curve, length in plan:
        if n == 0:
            t += pause_s
            continue
        for _ in range(n):
            t += 60 / 21
            stamp = (start + timedelta(seconds=round(t))).strftime("%Y-%m-%dT%H:%M:%SZ")
            rows.append([len(rows) + 1, round(t), stamp, len(rows) * 10 + 10, round(watts * 60 / 21, 1), watts,
                         21.0, length, 0, *curve])
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(fields)
        w.writerows(rows)


class ReplayToolTest(unittest.TestCase):
    def test_replay_finds_the_effort(self):
        import tools.coach_replay as replay_tool
        with tempfile.TemporaryDirectory() as tmp:
            export = Path(tmp) / "session.csv"
            write_export(export)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(replay_tool.main([str(export)]), 0)
        text = out.getvalue()
        self.assertIn("101 strokes, Easy about 110 W", text)
        self.assertIn("Interval 1: 1:00, 21 strokes, 152 W", text)
        self.assertIn("live cue: LOOKS GOOD", text)

    def test_a_long_pause_splits_the_export_into_two_saved_sessions(self):
        import json
        import tools.coach_replay as replay_tool
        with tempfile.TemporaryDirectory() as tmp:
            export = Path(tmp) / "session.csv"
            write_export(export, pause_s=400)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(replay_tool.main([str(export), "--save", tmp]), 0)
            records = [json.loads(p.read_text()) for p in sorted(Path(tmp).glob("*.json")) if ".strokes" not in p.name]
        self.assertIn("a pause of more than 5 min: 2 sessions, each saved", out.getvalue())
        self.assertEqual(len(records), 2)
        for r in records:  # each part keeps its own effort (the first one was lost before)
            self.assertEqual([i["strokes"] for i in r["intervals"]], [21])

    def test_unreadable_file(self):
        import tools.coach_replay as replay_tool
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "notes.csv"
            bad.write_text("a,b\n1,2\n")
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                self.assertEqual(replay_tool.main([str(bad)]), 1)
        self.assertIn("can't read it as a SmartRow export", err.getvalue())


if __name__ == "__main__":
    unittest.main()


class StallCheckInPageTest(unittest.TestCase):
    """The page's copy of the coach's stall check (photo cards) gives the coach's answers."""

    @unittest.skipUnless(__import__("shutil").which("node"), "needs node")
    def test_same_as_coach(self):
        import subprocess
        from smartrow_bridge.coach import stall_span
        from tests.test_coach import FADED, LATE, SHORT, STALLED
        curves = [STEADY, FULL, SHORT, FADED, LATE, STALLED, [0] * 24,
                  [128, 208, 272, 336, 384, 432, 480, 496, 512, 512, 512, 480, 480, 448, 416, 368, 320, 272, 208, 144,
                   96, 64, 48, 0]]
        src = PAGE.read_text(encoding="utf-8")
        js = src[src.index("const STALL_FLAT"):src.index("const sampleCm")]
        out = subprocess.run(["node", "-e", js + f"\nconsole.log(JSON.stringify({json.dumps(curves)}.map(stallSpan)));"],
                             capture_output=True, text=True, timeout=20, check=True).stdout
        self.assertEqual(json.loads(out), [list(stall_span(c)) if stall_span(c) else None for c in curves])


class CardCreditTest(unittest.TestCase):
    def test_cards_credit_matches_the_strava_first_line(self):
        from smartrow_bridge import intervals
        page = PAGE.read_text()
        self.assertIn(f'const CARD_CREDIT = "{intervals.STRAVA_FIRST_LINE.replace(chr(0xb7), chr(92) + "u00b7")}"', page)


class ExportWithoutLengthTest(unittest.TestCase):
    def test_replay_reads_an_export_without_stroke_length(self):
        import tools.coach_replay as replay_tool
        with tempfile.TemporaryDirectory() as tmp:
            export = Path(tmp) / "session.csv"
            write_export(export)
            lines = export.read_text().splitlines()
            head = lines[0].split(",")
            k = head.index("Stroke length (cm)")
            export.write_text("\n".join(",".join(c for j, c in enumerate(l.split(",")) if j != k) for l in lines) + "\n")
            strokes = list(replay_tool.strokes_from_csv(export))
        self.assertEqual({s.stroke_length_cm for s in strokes}, {0})
        self.assertEqual(len(strokes), 101)


    def test_replay_reads_stroke_length_without_its_unit(self):
        # The 2 Dec 2026 export calls the column "Stroke length" (values about 120-133).
        import tools.coach_replay as replay_tool
        with tempfile.TemporaryDirectory() as tmp:
            export = Path(tmp) / "session.csv"
            write_export(export)
            export.write_text(export.read_text().replace("Stroke length (cm)", "Stroke length", 1))
            strokes = list(replay_tool.strokes_from_csv(export))
            write_export(export)
            with_unit = list(replay_tool.strokes_from_csv(export))
        self.assertNotIn(0, {s.stroke_length_cm for s in strokes})
        self.assertEqual([s.stroke_length_cm for s in strokes], [s.stroke_length_cm for s in with_unit])


class PelotonIndexRouteTest(unittest.TestCase):
    def test_served_when_present_404_when_not(self):
        import tempfile
        import threading
        import urllib.error
        import urllib.request
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp, "classes.json")
            from smartrow_bridge.web.__main__ import ThreadingHTTPServer, make_handler
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("/nonexistent", tmp, str(index)))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{server.server_address[1]}/peloton/classes.json"
            try:
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(url)
                self.assertEqual(err.exception.code, 404)
                index.write_text('{"classes": []}')
                with urllib.request.urlopen(url) as r:
                    self.assertEqual(r.read(), b'{"classes": []}')
            finally:
                server.shutdown()


class NamedStepPageTest(unittest.TestCase):
    """The page's countdown (web page and floating window) gives the HAT's answers for named steps."""

    @unittest.skipUnless(__import__("shutil").which("node"), "needs node")
    def test_same_as_the_screen(self):
        import subprocess
        try:
            from smartrow_bridge.display import screens
        except ImportError:
            self.skipTest("Pillow not installed")
        from tests.test_display import NOW, named_workout
        cases = [named_workout(8.2), named_workout(59.0, step_elapsed_s=0.8), named_workout(55.0, step_elapsed_s=5.0),
                 named_workout(50.0, step_elapsed_s=9.0), named_workout(5.0, step_elapsed_s=5.0),
                 named_workout(55.0, step_elapsed_s=5.0, name="", next_name="")]
        src = PAGE.read_text(encoding="utf-8")
        js = (src[src.index("function fmtTime"):src.index("const signed")]
              + src[src.index("const wkName"):src.index("// A step's stroke-rate range")]
              + src[src.index("const CD_SOON_S"):src.index("let beepsOn")])
        run = ("const STALE_S = 5; let stateAt = 0; const performance = { now: () => 1000 * 1000 };\n" + js
               + f"\nconst out = {json.dumps(cases)}.map((st) => {{ stateAt = 1000 - (st.age_s || 0);"
               + " const cd = countdown(st); return cd ? [cd.phase, cd.text] : null; });"
               + "\nconsole.log(JSON.stringify(out));")
        out = subprocess.run(["node", "-e", run], capture_output=True, text=True, timeout=20, check=True).stdout
        want = []
        for st in cases:
            cd = screens.countdown(st, NOW)
            want.append([cd["phase"], cd["text"]] if cd else None)
        self.assertEqual(json.loads(out), want)

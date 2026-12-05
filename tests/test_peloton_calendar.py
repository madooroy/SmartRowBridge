import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from tests.test_peloton_plans import details
from tools import peloton_calendar as pc

CLASS = "b509df2da1de43bf9450c33b476fe336"
LINK = f"https://members.onepeloton.com/classes/rowing?modal=classDetailsModal&classId={CLASS}"


class StepsTest(unittest.TestCase):
    def test_one_step_per_stretch_as_percent_of_ftp(self):
        plan = [(60, 300, "Easy"), (360, 90, "Moderate"), (450, 30, "Max"), (480, 60, "Recovery")]
        self.assertEqual(pc.steps(plan), ["- 5m 58%", "- 1m30s 80%", "- 30s 128%", "- 1m 37%"])

    def test_a_gap_between_targets_is_recovery(self):
        self.assertEqual(pc.steps([(0, 60, "Easy"), (120, 60, "Challenging")]),
                         ["- 1m 58%", "- 1m 37%", "- 1m 102%"])

    def test_description_keeps_its_text_and_loses_old_steps(self):
        old = f"- 30m\n\nPeloton class: 30 min Endurance Row.\n{LINK} Class plan: about 22 min Easy."
        new = pc.new_description(old, ["- 5m 44-72%"])
        self.assertEqual(new, f"Peloton class: 30 min Endurance Row.\n{LINK} Class plan: about 22 min Easy.\n\n- 5m 44-72%\n")


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name)
        (self.cache / "classes").mkdir()
        (self.cache / "classes" / f"{CLASS}.json").write_text(json.dumps(
            details("30 min Endurance Row", 30, [(60, 1380, 0), (1380, 1800, 1)])))
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, events):
        def request(method, url, headers, json_body=None):
            self.calls.append((method, url, json_body))
            return events if method == "GET" else {}
        return request

    def test_adds_steps_to_planned_peloton_rows_only(self):
        events = [
            {"id": 1, "name": "Optional: 30 min Endurance Row", "type": "Rowing", "start_date_local": "2026-12-10T19:30:00",
             "description": f"- 30m\n\nPeloton class: 30 min Endurance Row.\n{LINK}", "workout_doc": {"steps": [{"duration": 1800}]}},
            {"id": 2, "name": "Z2 Pyramid", "type": "Ride", "description": "- 10m 60%"},  # not a Peloton row
            {"id": 3, "name": "Done already", "type": "Rowing", "description": f"{LINK}\n\n- 22m 58%\n- 7m 80%\n"},
        ]
        said = pc.run("key", self.cache, date(2026, 12, 4), request=self.fake(events))
        puts = [c for c in self.calls if c[0] == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertTrue(puts[0][1].endswith("/athlete/0/events/1"))
        self.assertTrue(puts[0][2]["description"].endswith("\n\n- 22m 58%\n- 7m 80%\n"))
        self.assertIn("oldest=2026-12-04&newest=2027-01-29&category=WORKOUT", self.calls[0][1])
        self.assertEqual(said, ["2026-12-10 Optional: 30 min Endurance Row: added 2 steps", "Done already: has its skyline"])

    def test_range_steps_from_before_are_redone(self):
        old = {"id": 5, "name": "Row", "type": "Rowing", "description": f"{LINK}\n\n- 22m 44-72%\n- 7m 72-88%\n"}
        self.assertEqual(pc.run("key", self.cache, date(2026, 12, 4), request=self.fake([old])), ["Row: added 2 steps"])
        self.assertEqual(self.calls[-1][2]["description"], f"{LINK}\n\n- 22m 58%\n- 7m 80%\n")

    def test_a_class_not_in_the_list_waits_and_dry_run_writes_nothing(self):
        other = LINK.replace(CLASS, "0" * 32)
        said = pc.run("key", self.cache, date(2026, 12, 4), dry_run=True,
                      request=self.fake([{"id": 4, "name": "New class", "type": "Rowing", "description": other},
                                         {"id": 1, "name": "Row", "type": "Rowing", "description": LINK}]))
        self.assertEqual(said, ["New class: class not in the Pi's list yet (next run)", "Row: would add 2 steps"])
        self.assertEqual([c[0] for c in self.calls], ["GET"])


if __name__ == "__main__":
    unittest.main()

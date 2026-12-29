"""Daily copy of the class library to a private GitHub repository (tools/publish_library.sh)."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "publish_library.sh"


class PublishLibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / "bin").mkdir()
        curl = t / "bin" / "curl"
        curl.write_text('#!/bin/bash\necho -n "$FAKE_CODE"\n')
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        subprocess.run(["git", "init", "-q", "-b", "main", "--bare", str(t / "remote.git")], check=True)
        (t / "peloton").mkdir()
        (t / "peloton" / "classes.json").write_text('{"classes": []}')
        (t / "cache").mkdir()
        (t / "cache" / "history.json").write_text("[]")
        self.t = t
        self.env = {**os.environ, "PATH": f"{t / 'bin'}:{os.environ['PATH']}", "HOME": str(t),
                    "SRB_LIBRARY_REPO": "madooroy/rowing-data", "SRB_LIBRARY_URL": str(t / "remote.git"),
                    "SRB_LIBRARY_WORK": str(t / "work"), "SRB_PELOTON_INDEX": str(t / "peloton" / "classes.json"),
                    "SRB_PELOTON_CACHE": str(t / "cache")}

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, code, **env):
        return subprocess.run(["bash", str(SCRIPT)], env={**self.env, "FAKE_CODE": code, **env},
                              capture_output=True, text=True)

    def pushed(self):
        r = subprocess.run(["git", "--git-dir", str(self.t / "remote.git"), "ls-tree", "-r", "--name-only", "main"],
                           capture_output=True, text=True)
        return r.stdout.split()

    def test_never_to_a_public_repository(self):
        r = self.run_script("200")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PUBLIC", r.stderr)
        self.assertEqual(self.pushed(), [])

    def test_nothing_sent_when_privacy_cant_be_checked(self):
        self.assertNotEqual(self.run_script("000").returncode, 0)
        self.assertNotEqual(self.run_script("403").returncode, 0)  # rate-limited: can't tell
        self.assertEqual(self.pushed(), [])

    def test_private_repository_gets_the_library(self):
        r = self.run_script("404")
        self.assertEqual(r.returncode, 0, r.stderr)
        files = self.pushed()
        self.assertTrue({"README.md", "peloton/classes.json", "peloton/history.json", "classes/README.md",
                         "classes/taken.md"} <= set(files), files)
        self.assertIn("unchanged", self.run_script("404").stdout)

    def test_does_nothing_until_set_up(self):
        r = self.run_script("404", SRB_LIBRARY_REPO="")
        self.assertEqual(r.returncode, 0)
        self.assertIn("not set up", r.stdout)
        self.assertEqual(self.pushed(), [])


class LibraryPagesTest(unittest.TestCase):
    CLASS = {"id": "abc", "t": "30 min Pop Row", "i": "Ash Pryor", "d": 1793000000, "m": 30, "len": 1920,
             "w": [60, 1860], "if": 0.73, "r": 7.1, "fav": True, "s": {"0": 900, "1": 600, "3": 40},
             "p": [[60, 60, 0, [18, 22]], [240, 600, 1, None], [900, 40, 3, None]], "dr": [[120, 75]],
             "taken": [[1793500000, None], [1794000000, "s1"]]}

    def test_pages_and_skylines(self):
        import json
        import sys
        sys.path.insert(0, str(ROOT / "tools"))
        import library_pages
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp, "classes.json")
            src.write_text(json.dumps({"classes": [self.CLASS, {**self.CLASS, "id": "def", "m": 20, "taken": []}]}))
            out = Path(tmp, "classes")
            r = library_pages.build(src, out, "11 Dec 2026, 06:17")
            self.assertEqual(r["lengths"], [20, 30])
            svg = (out / "sky" / "abc.svg").read_text()
            self.assertIn(library_pages.DRILL, svg)  # drill stretch shown, as on the Pi's page
            self.assertIn("#eb4b41", svg)  # the Max block
            page = (out / "30-min.md").read_text()
            self.assertIn('<img src="sky/abc.svg"', page)
            self.assertIn("classId=abc", page)
            self.assertIn("★ 30 min Pop Row", page)
            self.assertIn("✓ 2×", page)
            self.assertIn("Moderate 10:00 · Max 0:40", page)
            self.assertNotIn("06:17", page)  # only the front page carries the date, so pages change only with the classes
            self.assertIn("06:17", (out / "README.md").read_text())
            self.assertIn("abc", (out / "taken.md").read_text())
            self.assertNotIn("def", (out / "taken.md").read_text())
            self.assertIn("easiest first](30-min-easiest.md)", (out / "README.md").read_text())

            # easiest first: lowest IF first, a class without one last
            more = [self.CLASS, {**self.CLASS, "id": "low", "if": 0.55}, {**self.CLASS, "id": "none", "if": None},
                    {**self.CLASS, "id": "high", "if": 0.9}]
            src.write_text(json.dumps({"classes": more}))
            library_pages.build(src, out, "")
            page = (out / "30-min-easiest.md").read_text()
            self.assertLess(page.index("classId=low"), page.index("classId=abc"))
            self.assertLess(page.index("classId=abc"), page.index("classId=high"))
            self.assertLess(page.index("classId=high"), page.index("classId=none"))
            self.assertIn("[hardest first](30-min-hardest.md)", page)
            self.assertIn("[newest first](30-min.md)", page)
            (out / "sky" / "gone.svg").write_text("old")
            library_pages.build(src, out, "")
            self.assertFalse((out / "sky" / "gone.svg").exists())  # a class no longer listed loses its skyline

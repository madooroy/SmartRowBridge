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
        self.assertEqual(sorted(self.pushed()), ["README.md", "peloton/classes.json", "peloton/history.json"])
        self.assertIn("unchanged", self.run_script("404").stdout)

    def test_does_nothing_until_set_up(self):
        r = self.run_script("404", SRB_LIBRARY_REPO="")
        self.assertEqual(r.returncode, 0)
        self.assertIn("not set up", r.stdout)
        self.assertEqual(self.pushed(), [])

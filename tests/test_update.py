"""The web page's Update button: checking GitHub, the rowing guard, and the install request."""

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from smartrow_bridge import status
from smartrow_bridge.protocol import RowingMetrics
from smartrow_bridge.web import update
from smartrow_bridge.web.__main__ import serve

ROOT = Path(__file__).resolve().parent.parent
VERSION = {"commit": "abc123", "branch": "interval-coach", "date": "2026-12-05T21:45:43-05:00",
           "subject": "Progress charts", "remote": "https://github.com/madooroy/SmartRowBridge.git"}


def compare(ahead=2, behind=0):
    return {"ahead_by": ahead, "behind_by": behind, "commits": [
        {"commit": {"message": f"Change {k}\n\nbody", "committer": {"date": "2026-12-10T14:20:00Z"}}}
        for k in range(ahead)]}


class NewerTest(unittest.TestCase):
    def setUp(self):
        update._cache.update(key=None, time=0.0, value=None)

    def test_repo_from_remote(self):
        self.assertEqual(update.github_repo("https://github.com/madooroy/SmartRowBridge.git"), "madooroy/SmartRowBridge")
        self.assertEqual(update.github_repo("git@github.com:madooroy/smartrow-bridge.git"), "madooroy/smartrow-bridge")
        self.assertIsNone(update.github_repo("/home/pi/somewhere"))

    def test_newer_commits_and_cache(self):
        calls = []
        def fetch(url):
            calls.append(url)
            return compare(2)
        n = update.newer(VERSION, fetch=fetch, now=1000)
        self.assertTrue(n["available"])
        self.assertEqual([c["subject"] for c in n["commits"]], ["Change 0", "Change 1"])
        self.assertIn("compare/abc123...interval-coach", calls[0])
        update.newer(VERSION, fetch=fetch, now=1100)  # page opened again soon: no second call
        self.assertEqual(len(calls), 1)
        update.newer(VERSION, fetch=fetch, now=1000 + update.CHECK_CACHE_S + 1)
        self.assertEqual(len(calls), 2)

    def test_no_button_when_up_to_date_diverged_offline_or_unknown(self):
        self.assertFalse(update.newer(VERSION, fetch=lambda u: compare(0), now=1)["available"])
        update._cache.update(key=None)
        self.assertFalse(update.newer(VERSION, fetch=lambda u: compare(2, behind=1), now=1)["available"])  # local commits
        update._cache.update(key=None)
        def offline(url):
            raise OSError("no network")
        n = update.newer(VERSION, fetch=offline, now=1)
        self.assertFalse(n["available"])
        self.assertIn("couldn't check", n["error"])
        self.assertFalse(update.newer(None, fetch=offline)["available"])

    def test_rowing_guard(self):
        self.assertFalse(update.rowing(None))
        self.assertTrue(update.rowing({"age_s": 1, "rowing": True}))
        self.assertTrue(update.rowing({"age_s": 1, "rowing": False, "coach": {"idle": False}}))  # < 30 s since a stroke
        self.assertFalse(update.rowing({"age_s": 1, "rowing": False, "coach": {"idle": True}}))
        self.assertFalse(update.rowing({"age_s": 60, "rowing": True}))  # bridge stopped: nothing to interrupt


class InstallRequestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = str(self.dir / "status.json")
        self.updates = self.dir / "update"
        self.updates.mkdir()
        self.patch = mock.patch.object(update, "UPDATE_DIR", str(self.updates))
        self.patch.start()
        self.server = serve(0, self.path, host="127.0.0.1", session_dir=str(self.dir / "s"))
        self.host = f"127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.patch.stop()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def post(self, origin):
        req = urllib.request.Request(f"http://{self.host}/update/install", method="POST", data=b"",
                                     headers={"Origin": origin} if origin else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def write_status(self, rowing):
        st = status.build(status.CONNECTED, "SmartRow-07", True, False, "SmartRow", "PiRower", RowingMetrics(),
                          rowing=rowing, now=time.time())
        status.write(self.path, st)

    def test_only_from_this_page(self):
        self.assertEqual(self.post("http://evil.example"), 403)
        self.assertEqual(self.post(None), 403)
        self.assertFalse((self.updates / "request").exists())

    def test_never_while_rowing(self):
        self.write_status(rowing=True)
        self.assertEqual(self.post(f"http://{self.host}"), 409)
        self.assertFalse((self.updates / "request").exists())

    def test_request_written(self):
        self.write_status(rowing=False)
        self.assertEqual(self.post(f"http://{self.host}"), 202)
        self.assertTrue((self.updates / "request").exists())
        (self.updates / "status.json").write_text(json.dumps({"state": "running", "step": "install", "time": time.time()}))
        self.assertEqual(self.post(f"http://{self.host}"), 409)  # one at a time
        with urllib.request.urlopen(f"http://{self.host}/update.json", timeout=5) as r:
            body = json.loads(r.read())
        self.assertEqual(body["progress"]["step"], "install")
        self.assertNotIn("newer", body)  # GitHub only asked with ?check=1 (when the page opens)

    def test_unknown_post_route(self):
        req = urllib.request.Request(f"http://{self.host}/status.json", method="POST", data=b"",
                                     headers={"Origin": f"http://{self.host}"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 404)


class UpdaterScriptTest(unittest.TestCase):
    def test_script_updates_from_the_installed_version(self):
        # a plain `git pull` in the clone moves HEAD past what install.sh installed: the script must
        # still install (and roll back to) the recorded version, not say "Already up to date"
        script = (ROOT / "tools" / "update_pi.sh").read_text()
        self.assertIn("/opt/smartrow-bridge/VERSION.json", script)
        self.assertIn("merge-base --is-ancestor \"$INSTALLED\" \"$OLD\"", script)
        self.assertLess(script.index("OLD=$INSTALLED"), script.index('if [[ "$NEW" == "$OLD" ]]'))

    def test_script_and_units(self):
        script = (ROOT / "tools" / "update_pi.sh").read_text()
        self.assertIn("pull --ff-only", script)
        self.assertNotIn("--force", script)
        self.assertNotIn("reset --hard", script)
        self.assertIn("reset --keep", script)
        service = (ROOT / "deploy" / "smartrow-update.service").read_text()
        self.assertIn("/run/smartrow-update.sh", service)  # runs a copy: the pull may change the script
        install = (ROOT / "install.sh").read_text()
        self.assertIn("smartrow-update.path", install)
        self.assertIn("VERSION.json", install)
        self.assertIn("ReadWritePaths=-/var/lib/smartrow-bridge/update",
                      (ROOT / "deploy" / "smartrow-web.service").read_text())


if __name__ == "__main__":
    unittest.main()


class BondingTest(unittest.TestCase):
    def test_keys_kept_in_a_file_and_pairing_logged(self):
        from smartrow_bridge import peripheral
        self.assertEqual(peripheral.KEYS_FILE, "/var/lib/smartrow-bridge/bluetooth-keys.json")
        src = (ROOT / "smartrow_bridge" / "peripheral.py").read_text()
        self.assertIn('self.device.config.keystore = f"JsonKeyStore:{KEYS_FILE}"', src)

        class Conn:
            peer_address = "AA:BB:CC:DD:EE:FF"
            def __init__(self):
                self.handlers = {}
            def on(self, event, fn):
                self.handlers[event] = fn
        conn = Conn()
        peripheral._log_security(conn)
        self.assertEqual(set(conn.handlers), {"pairing_start", "pairing", "pairing_failure",
                                              "connection_encryption_change", "connection_encryption_failure"})
        with self.assertLogs("smartrow_bridge.peripheral", "WARNING") as logs:
            conn.handlers["pairing_failure"](5)
        self.assertIn("Pairing with AA:BB:CC:DD:EE:FF failed", logs.output[0])

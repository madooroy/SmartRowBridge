import json
import os
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from smartrow_bridge import setup_apply, status
from smartrow_bridge.protocol import RowingMetrics
from smartrow_bridge.web import setup
from smartrow_bridge.web.__main__ import serve


class Dirs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name, "state")
        self.run = Path(self.tmp.name, "run")
        self.run.mkdir()
        self.patches = [mock.patch.object(setup, "STATE_DIR", str(self.state)),
                        mock.patch.object(setup, "REQUEST_DIR", str(self.run)),
                        mock.patch.object(setup_apply, "REQUEST_DIR", str(self.run)),
                        mock.patch.object(setup, "ITERATIONS", 1000)]
        for p in self.patches:
            p.start()
        setup._fails.update(n=0, until=0.0)
        setup._fails_loaded[0] = False
        setup._last_action[0] = 0.0

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()


class PinTest(Dirs):
    def test_first_pin_sets_then_checks(self):
        self.assertFalse(setup.pin_set())
        self.assertIsNone(setup.sign_in("123", new=True)[0])  # too short
        self.assertIsNone(setup.sign_in("123456")[0])  # not choosing: no PIN is set by a plain sign-in
        token, msg = setup.sign_in("123456", new=True)
        self.assertEqual(msg, "PIN set.")
        self.assertTrue(setup.pin_set())
        self.assertTrue(setup.signed_in(f"x=1; {setup.COOKIE}={token}"))
        self.assertIsNone(setup.sign_in("654321")[0])
        self.assertIsNone(setup.sign_in("654321", new=True)[0])  # set already: choosing is refused
        self.assertIsNotNone(setup.sign_in("123456")[0])
        pin = json.loads((self.state / "pin.json").read_text())
        self.assertNotIn("123456", json.dumps(pin))  # only the hash
        self.assertEqual(stat.S_IMODE(os.stat(self.state / "pin.json").st_mode), 0o600)
        self.assertNotIn(token, (self.state / "tokens.json").read_text())  # only the token's hash

    def test_wrong_pins_wait_for_everyone(self):
        setup.sign_in("123456", new=True)
        now = time.time()
        for _ in range(setup.FREE_TRIES):
            setup.sign_in("000000", now=now)
        self.assertGreaterEqual(setup.wait_s(now), setup.MIN_WAIT_S - 1)
        self.assertIsNone(setup.sign_in("123456", now=now)[0])  # even the right one waits
        setup._fails_loaded[0] = False  # a restart of the page: the wait is kept
        setup._fails.update(n=0, until=0.0)
        self.assertGreaterEqual(setup.wait_s(now), setup.MIN_WAIT_S - 1)
        self.assertIsNotNone(setup.sign_in("123456", now=now + setup.MIN_WAIT_S + 1)[0])

    def test_sign_out_expiry_and_change(self):
        t1, _ = setup.sign_in("123456", new=True)
        t2, _ = setup.sign_in("123456")
        setup.sign_out(f"{setup.COOKIE}={t1}")
        self.assertFalse(setup.signed_in(f"{setup.COOKIE}={t1}"))
        self.assertTrue(setup.signed_in(f"{setup.COOKIE}={t2}"))
        later = time.time() + (setup.SIGNED_IN_DAYS + 1) * 86400
        self.assertFalse(setup.signed_in(f"{setup.COOKIE}={t2}", later))
        self.assertIsNone(setup.change_pin("000000", "7654321")[0])  # the current PIN is needed
        t3, _ = setup.change_pin("123456", "7654321")
        self.assertFalse(setup.signed_in(f"{setup.COOKIE}={t2}"))  # every other device signs in again
        self.assertTrue(setup.signed_in(f"{setup.COOKIE}={t3}"))
        self.assertIsNotNone(setup.sign_in("7654321")[0])

    def test_bad_cookie_values(self):
        setup.sign_in("123456", new=True)
        for c in (None, "", f"{setup.COOKIE}=short", f"{setup.COOKIE}=" + "x" * 300, f"{setup.COOKIE}=a;b"):
            self.assertFalse(setup.signed_in(c))


class RequestTest(Dirs):
    def test_clean_request(self):
        self.assertIsNone(setup.clean_request({"action": "rm -rf"}))
        self.assertIsNone(setup.clean_request({"action": "intervals_set", "key": 5}))
        self.assertIsNone(setup.clean_request({"action": "intervals_set", "key": "x" * 5000}))
        self.assertEqual(setup.clean_request({"action": "intervals_set", "key": " abc ", "extra": 1}),
                         {"action": "intervals_set", "key": "abc"})

    def test_hand_over_take_and_answer(self):
        rid = setup.hand_over({"action": "intervals_test"})
        path = self.run / setup.REQUEST_FILE
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertTrue(setup.busy())
        req = setup_apply.take()
        self.assertEqual((req["id"], req["action"]), (rid, "intervals_test"))
        self.assertFalse(path.exists())  # taken once
        self.assertIsNone(setup.result(rid))
        setup_apply.answer(rid, True, "Connected as X.")
        self.assertEqual(setup.result(rid)["message"], "Connected as X.")
        self.assertIsNone(setup.result("0" * 16))

    def test_take_refuses_links_old_and_odd(self):
        target = self.run / "elsewhere.json"
        target.write_text(json.dumps({"id": "0" * 16, "time": time.time(), "action": "intervals_test"}))
        os.symlink(target, self.run / setup.REQUEST_FILE)
        self.assertIsNone(setup_apply.take())
        self.assertFalse((self.run / setup.REQUEST_FILE).exists())
        (self.run / setup.REQUEST_FILE).write_text(json.dumps({"id": "0" * 16, "time": time.time() - 999}))
        self.assertIsNone(setup_apply.take())
        (self.run / setup.REQUEST_FILE).mkdir()  # a folder: removed, or the path unit would fire forever
        self.assertIsNone(setup_apply.take())
        self.assertFalse((self.run / setup.REQUEST_FILE).exists())
        (self.run / setup.REQUEST_FILE).write_text("not json")
        self.assertIsNone(setup_apply.take())
        (self.run / setup.REQUEST_FILE).write_text(json.dumps({"id": "../x", "time": time.time()}))
        self.assertIsNone(setup_apply.take())


class StaleTest(Dirs):
    def test_untaken_request_goes_after_a_while(self):
        setup.hand_over({"action": "intervals_set", "key": "abc123def456"})
        p = self.run / setup.REQUEST_FILE
        old = time.time() - setup.STALE_REQUEST_S - 5
        os.utime(p, (old, old))
        self.assertFalse(setup.busy())
        self.assertFalse(p.exists())

    def test_rate_limit(self):
        self.assertFalse(setup.too_soon(100.0))
        self.assertTrue(setup.too_soon(101.0))
        self.assertFalse(setup.too_soon(103.0))

    def test_helper_answers_even_when_it_fails(self):
        rid = setup.hand_over({"action": "intervals_test"})
        with mock.patch.object(setup_apply, "do", side_effect=KeyError("x")), \
             mock.patch.dict(os.environ, {"SRB_INTERVALS_KEY_FILE": str(Path(self.tmp.name, "k")),
                                          "SRB_STRAVA_FILE": str(Path(self.tmp.name, "s"))}):
            setup_apply.main()
        self.assertFalse(setup.result(rid)["ok"])
        self.assertEqual(setup.known_state()["intervals"], False)


class ApplyTest(Dirs):
    def setUp(self):
        super().setUp()
        self.key = str(Path(self.tmp.name, "etc", "intervals.key"))
        self.strava = str(Path(self.tmp.name, "etc", "strava.json"))
        self.pending = str(Path(self.tmp.name, "etc", "strava.pending.json"))
        self.status = str(Path(self.tmp.name, "status.json"))

    def do(self, **req):
        with mock.patch("subprocess.run") as run:  # nothing is restarted: the bridge notices the key itself
            out = setup_apply.do(req, self.key, self.strava, self.status, self.pending)
        run.assert_not_called()
        return out

    def test_intervals_key_saved_only_when_it_works(self):
        self.assertFalse(self.do(action="intervals_set", key="no!")["ok"])
        with mock.patch("smartrow_bridge.intervals.athlete_name", side_effect=RuntimeError("401")):
            out = self.do(action="intervals_set", key="abcdef123456")
        self.assertFalse(out["ok"])
        self.assertFalse(Path(self.key).exists())
        with mock.patch("smartrow_bridge.intervals.athlete_name", return_value="Marc"):
            out = self.do(action="intervals_set", key="abcdef 123456")
        self.assertTrue(out["ok"])
        self.assertIn("Marc", out["message"])
        self.assertNotIn("abcdef", json.dumps(out))  # never the key in an answer
        self.assertEqual(Path(self.key).read_text().strip(), "abcdef123456")
        self.assertEqual(stat.S_IMODE(os.stat(self.key).st_mode), 0o600)
        self.assertTrue(self.do(action="intervals_remove")["ok"])
        self.assertFalse(Path(self.key).exists())

    def test_strava_flow(self):
        self.assertFalse(self.do(action="strava_start", client_id="12a", client_secret="f" * 40)["ok"])
        out = self.do(action="strava_start", client_id="12345", client_secret="ab" * 20)
        self.assertTrue(out["ok"])
        self.assertIn("client_id=12345", out["url"])
        self.assertNotIn("ab" * 20, json.dumps(out))
        self.assertEqual(stat.S_IMODE(os.stat(self.pending).st_mode), 0o600)
        self.assertFalse(self.do(action="strava_finish", url="http://localhost/?nothing")["ok"])
        self.assertFalse(self.do(action="strava_finish",
                                 url="http://localhost/exchange_token?code=abcdef123456&scope=read")["ok"])
        got = {"access_token": "a", "refresh_token": "r", "expires_at": 1, "athlete": {"firstname": "Marc"}}
        with mock.patch("smartrow_bridge.strava.exchange_code", return_value=got):
            out = self.do(action="strava_finish",
                          url="http://localhost/exchange_token?state=&code=abcdef123456&scope=read,activity:write,activity:read_all")
        self.assertTrue(out["ok"], out)
        self.assertIn("Marc", out["message"])
        self.assertFalse(Path(self.pending).exists())
        saved = json.loads(Path(self.strava).read_text())
        self.assertEqual((saved["client_id"], saved["refresh_token"]), ("12345", "r"))
        self.assertTrue(self.do(action="strava_remove")["ok"])
        self.assertFalse(Path(self.strava).exists())

    def test_finish_without_start(self):
        self.assertFalse(self.do(action="strava_finish", url="http://localhost/?code=abcdef123456")["ok"])


class RoutesTest(Dirs):
    def setUp(self):
        super().setUp()
        self.path = str(Path(self.tmp.name, "status.json"))
        self.server = serve(0, self.path, host="127.0.0.1", session_dir=str(Path(self.tmp.name, "sessions")))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cookie = None

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def call(self, route, body=None, origin=True):
        headers = {"Origin": self.base} if origin else {}
        if self.cookie:
            headers["Cookie"] = self.cookie
        data = None if body is None else json.dumps(body).encode()
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + route, data=data, headers=headers,
                                     method="POST" if data is not None or route in ("/setup/signout",) else "GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                c = r.headers.get("Set-Cookie")
                if c:
                    self.cookie = c.split(";", 1)[0]
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw or b"{}")
            except ValueError:
                return e.code, {"text": raw.decode()}

    def test_sign_in_then_checklist_and_action(self):
        self.assertEqual(self.call("/setup/state.json")[1]["pin_set"], False)
        self.assertEqual(self.call("/setup.json")[0], 401)
        self.assertEqual(self.call("/setup/action", {"action": "intervals_test"})[0], 401)
        self.assertEqual(self.call("/setup/pin", {"pin": "123456", "new": True}, origin=False)[0], 403)  # not from this page
        code, body = self.call("/setup/pin", {"pin": "123456", "new": True})
        self.assertEqual(code, 200)
        self.assertTrue(self.call("/setup/state.json")[1]["signed_in"])
        code, body = self.call("/setup.json")
        self.assertEqual(code, 200)
        self.assertIn("pi", body)
        self.assertIsNone(body["setup"])  # the bridge isn't writing its status
        code, body = self.call("/setup/action", {"action": "intervals_set", "key": "abc123def456"})
        self.assertEqual(code, 202)
        rid = body["id"]
        self.assertEqual(self.call("/setup/action", {"action": "intervals_test"})[0], 409)  # one at a time
        setup._last_action[0] = 0.0
        self.assertTrue(self.call(f"/setup/result.json?id={rid}")[1]["waiting"])
        setup_apply.take()
        setup_apply.answer(rid, True, "Connected as Marc.")
        self.assertEqual(self.call(f"/setup/result.json?id={rid}")[1]["message"], "Connected as Marc.")
        self.assertEqual(self.call("/setup/action", {"action": "nope"})[0], 400)
        setup_apply.write_state(str(Path(self.tmp.name, "no.key")), str(Path(self.tmp.name, "no.json")))
        self.assertIs(self.call("/setup.json")[1]["setup"]["intervals"], False)  # the helper's view, at once
        self.assertEqual(self.call("/setup/signout", {})[0], 200)
        self.assertEqual(self.call("/setup.json")[0], 401)

    def test_cookie_is_httponly_strict(self):
        req = urllib.request.Request(self.base + "/setup/pin", data=json.dumps({"pin": "123456", "new": True}).encode(),
                                     headers={"Origin": self.base, "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            c = r.headers.get("Set-Cookie")
        self.assertIn("HttpOnly", c)
        self.assertIn("SameSite=Strict", c)

    def test_checklist_never_has_keys(self):
        self.call("/setup/pin", {"pin": "123456", "new": True})
        status.write(self.path, status.build(status.CONNECTED, "SmartRow", True, False, None, "PiRower",
                                             RowingMetrics(), rowing=False,
                                             setup={"coach": True, "intervals": True, "strava": False}))
        # a key through the whole path: page -> helper -> answer; it never comes back
        rid = self.call("/setup/action", {"action": "intervals_set", "key": "SECRETKEY123456"})[1]["id"]
        key_file, strava_file = str(Path(self.tmp.name, "intervals.key")), str(Path(self.tmp.name, "strava.json"))
        req = setup_apply.take()
        with mock.patch("smartrow_bridge.intervals.athlete_name", return_value="Marc"):
            out = setup_apply.do(req, key_file, strava_file, self.path)
        setup_apply.write_state(key_file, strava_file)
        setup_apply.answer(rid, out.pop("ok"), out.pop("message"), **out)
        self.assertEqual(Path(key_file).read_text().strip(), "SECRETKEY123456")
        raw = json.dumps([self.call(f"/setup/result.json?id={rid}")[1], self.call("/setup.json")[1],
                          self.call("/setup/state.json")[1]])
        self.assertNotIn("SECRETKEY", raw)
        body = self.call("/setup.json")[1]
        self.assertEqual(body["setup"]["intervals"], True)
        self.assertTrue(body["bridge"]["running"])


if __name__ == "__main__":
    unittest.main()

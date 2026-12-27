import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless(importlib.util.find_spec("pyflakes"), "pyflakes not installed")
class PyflakesTest(unittest.TestCase):
    def test_no_warnings(self):
        r = subprocess.run([sys.executable, "-m", "pyflakes", "smartrow_bridge", "tests", "tools"],
                           cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.stdout + r.stderr, "")


class ShellScriptsTest(unittest.TestCase):
    def test_parse(self):
        for f in ("install.sh", "tools/wifi_watchdog.sh"):
            r = subprocess.run(["bash", "-n", str(ROOT / f)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f + r.stderr)


class WifiWatchdogTest(unittest.TestCase):
    """tools/wifi_watchdog.sh with stand-ins for ping, arping, ip and nmcli."""

    def run_watchdog(self, ping_ok: bool, neigh: str, arping: bool | None = None, env_extra=None,
                     pinged_before: bool = False):
        import tempfile
        d = Path(tempfile.mkdtemp())
        bin_dir = d / "bin"
        bin_dir.mkdir()
        stubs = {
            "ping": f"exit {0 if ping_ok else 1}",
            "ip": 'if [ "$1" = "-4" ]; then echo "default via 192.168.1.1 dev wlan0"; '
                  f'else echo "192.168.1.1 lladdr aa:bb:cc:dd:ee:ff {neigh}"; fi',
            "nmcli": f'echo "nmcli $*" >> "{d}/nmcli.log"',
            "sleep": "exit 0",
        }
        if arping is not None:
            stubs["arping"] = f"exit {0 if arping else 1}"
        for name, body in stubs.items():
            (bin_dir / name).write_text("#!/bin/bash\n" + body + "\n")
            (bin_dir / name).chmod(0o755)
        state = d / "state"
        state.write_text("1\n")  # one failed minute already: the next failure reconnects
        if pinged_before:
            (d / "state.pings").write_text("")
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "SRB_WIFI_STATE": str(state), **(env_extra or {})}
        out = subprocess.run(["bash", str(ROOT / "tools/wifi_watchdog.sh")], env=env, capture_output=True, text=True)
        log = (d / "nmcli.log").read_text() if (d / "nmcli.log").exists() else ""
        return out.stdout, log, state.read_text() if state.exists() else ""

    def test_router_that_drops_ping_but_answers_arp(self):
        out, nmcli, state = self.run_watchdog(ping_ok=False, neigh="REACHABLE")
        self.assertEqual(nmcli, "")
        self.assertIn("answers again", out)
        out, nmcli, _ = self.run_watchdog(ping_ok=False, neigh="FAILED", arping=True)
        self.assertEqual(nmcli, "")

    def test_arp_alone_doesnt_count_for_a_router_that_answers_ping(self):
        out, nmcli, _ = self.run_watchdog(ping_ok=False, neigh="REACHABLE", arping=True, pinged_before=True)
        self.assertIn("disconnect wlan0", nmcli)

    def test_settings_file_is_read(self):
        unit = (ROOT / "deploy/smartrow-wifi-watchdog.service").read_text()
        self.assertIn("EnvironmentFile=-/etc/default/smartrow-bridge", unit)

    def test_router_gone_reconnects(self):
        out, nmcli, state = self.run_watchdog(ping_ok=False, neigh="FAILED", arping=False)
        self.assertIn("disconnect wlan0", nmcli)
        self.assertIn("connect wlan0", nmcli)

    def test_can_be_turned_off(self):
        out, nmcli, _ = self.run_watchdog(ping_ok=False, neigh="FAILED", env_extra={"SRB_WIFI_WATCHDOG": "off"})
        self.assertEqual((out, nmcli), ("", ""))


if __name__ == "__main__":
    unittest.main()

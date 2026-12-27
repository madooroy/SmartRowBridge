import asyncio
import unittest
from unittest import mock

from smartrow_bridge import central


class FakeClient:
    def __init__(self):
        self.is_connected = True
        self.services = []
        self.disconnects = 0

    async def disconnect(self):
        self.disconnects += 1
        self.is_connected = False


class RestTest(unittest.TestCase):
    def run_link(self, idle_s, rest_after_s, seconds=0.3, app_attached=False):
        link = central.PulleyLink("hci0", "AA:BB:CC:DD:EE:FF", "SmartRow", (), lambda *a: None)
        client = FakeClient()
        link._client = client
        link.rest_after_s = rest_after_s
        link.idle_s = lambda: idle_s
        link.keep_awake = lambda: app_attached
        scans = []

        async def scan():
            scans.append(1)
            await asyncio.Event().wait()  # the pulley is asleep: never found

        link._scan = scan

        async def go():
            task = asyncio.create_task(link.run())
            await asyncio.sleep(seconds)
            client.before_stop = client.disconnects  # (stopping the bridge lets go of it too)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        with mock.patch.object(central, "REST_CHECK_S", 0.02), mock.patch.object(central, "REST_HOLD_S", 0.1), \
                mock.patch.object(central, "RETRY_DELAY_S", 0.01):
            asyncio.run(go())
        return link, client, scans

    def test_an_idle_pulley_is_let_go_then_looked_for_after_the_hold(self):
        link, client, scans = self.run_link(idle_s=700, rest_after_s=600)
        self.assertEqual(client.before_stop, 1)
        self.assertTrue(link.resting)
        self.assertEqual(len(scans), 1)  # looked for again after REST_HOLD_S: a pull wakes it

    def test_kept_while_the_smartrow_app_is_attached(self):
        link, client, scans = self.run_link(idle_s=3000, rest_after_s=600, app_attached=True)
        self.assertEqual(client.before_stop, 0)
        self.assertFalse(link.resting)

    def test_let_go_anyway_after_an_hour_with_the_app_left_attached(self):
        link, client, scans = self.run_link(idle_s=3700, rest_after_s=600, app_attached=True)
        self.assertTrue(link.resting)

    def test_kept_while_rowing_or_when_off(self):
        for idle, after in ((30, 600), (99999, 0)):
            link, client, scans = self.run_link(idle_s=idle, rest_after_s=after)
            self.assertEqual(client.before_stop, 0)
            self.assertFalse(link.resting)
            self.assertEqual(scans, [])


if __name__ == "__main__":
    unittest.main()


class ScanWindowsTest(unittest.TestCase):
    def test_the_scan_lock_is_let_go_between_windows(self):
        """While the pulley sleeps, the heart-rate strap gets its turn to scan."""
        link = central.PulleyLink("hci0", "AA:BB:CC:DD:EE:FF", "SmartRow", (), lambda *a: None)
        scanners = []

        class Scanner:
            def __init__(self, cb, adapter):
                self.cb = cb
                scanners.append(self)

            async def __aenter__(self):
                if len(scanners) == 3:  # the third window sees the pulley
                    from types import SimpleNamespace
                    self.cb(SimpleNamespace(address="AA:BB:CC:DD:EE:FF", name="SmartRow"),
                            SimpleNamespace(service_uuids=[], local_name="SmartRow"))
                return self

            async def __aexit__(self, *a):
                return False

        got_turn = []

        async def strap():
            while len(got_turn) < 2:
                async with link.scan_lock:
                    got_turn.append(len(scanners))
                await asyncio.sleep(0.005)

        async def go():
            s = asyncio.create_task(strap())
            device, _ = await link._scan()
            await s
            return device

        with mock.patch.object(central, "BleakScanner", Scanner), mock.patch.object(central, "SCAN_WINDOW_S", 0.03), \
                mock.patch.object(central, "SCAN_GAP_S", 0.02):
            device = asyncio.run(asyncio.wait_for(go(), 2))
        self.assertEqual(device.address, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(len(scanners), 3)
        self.assertTrue(got_turn)  # the strap scanned in between

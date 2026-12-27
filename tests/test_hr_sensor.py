import asyncio
import struct
import unittest
from types import SimpleNamespace
from unittest import mock

from smartrow_bridge import advertising, config
from smartrow_bridge.peripheral import BridgePeripheral


def ad_structures(data: bytes) -> dict[int, bytes]:
    out, i = {}, 0
    while i < len(data):
        n = data[i]
        out[data[i + 1]] = data[i + 2:i + 1 + n]
        i += n + 1
    return out


class AdvertisingTest(unittest.TestCase):
    def test_listed_as_a_heart_rate_monitor(self):
        adv, scan_rsp = advertising.heart_rate("PiRower HR")
        self.assertLessEqual(len(adv), advertising.MAX_AD_LEN)
        self.assertLessEqual(len(scan_rsp), advertising.MAX_AD_LEN)
        ads = ad_structures(adv)
        self.assertEqual(ads[0x03], struct.pack("<H", 0x180D))  # Heart Rate service
        self.assertEqual(ads[0x19], struct.pack("<H", 0x0341))  # appearance: heart rate belt
        self.assertEqual(ads[0x09], b"PiRower HR")  # whole name in the advertisement
        self.assertNotIn(b"SmartRow", adv + scan_rsp)
        self.assertNotIn(struct.pack("<H", 0x1826), adv)  # not a rower


def pulley_services():
    """The SmartRow pulley's own service, as the central captures it (one notify, one write)."""
    from smartrow_bridge.gatt_spec import CharSpec, ServiceSpec
    base = "-0000-1000-8000-00805f9b34fb"
    return [ServiceSpec("00001234" + base, [CharSpec("00001236" + base, 0x10, frozenset({"notify"})),
                                            CharSpec("00001235" + base, 0x12, frozenset({"write-without-response"}))])]


def peripheral(hr_sensor=("F2:53:52:4F:57:33", "PiRower HR"), services=None):
    return BridgePeripheral(transport="usb:0", clone_address="F2:53:52:4F:57:31", clone_name="SmartRow",
                            fitness_address="F2:53:52:4F:57:32", fitness_name="PiRower",
                            pulley=SimpleNamespace(services=services if services is not None else pulley_services(),
                                                   manufacturer_data={}),
                            on_clone_write=lambda h, d: None, hr_sensor=hr_sensor)


class OneAppTest(unittest.TestCase):
    """PiRower HR serves one app at a time: no advertising again on a connection (the dongle's limit)."""

    def test_no_restart_on_connection(self):
        p = peripheral()
        p._legacy_advertising = False
        conn = SimpleNamespace(self_address="F2:53:52:4F:57:33", peer_address="AA:BB:CC:DD:EE:FF",
                               handle=0x40, on=lambda *a: None)
        with self.assertLogs("smartrow_bridge.peripheral", "INFO") as logs:
            p._on_connection(conn)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Central connected to", logs.output[0])
        self.assertFalse(hasattr(p, "_restart_hr_advertising"))


class GattTest(unittest.TestCase):
    def test_heart_rate_service_only_when_asked(self):
        uuids = lambda p: [str(s.uuid).upper() for s in p._build_services()]
        self.assertTrue(any("180D" in u for u in uuids(peripheral())))
        self.assertFalse(any("180D" in u for u in uuids(peripheral(None))))

    def test_measurement_is_standard(self):
        p = peripheral()
        p._build_services()
        p.device = SimpleNamespace(notify_subscribers=mock.AsyncMock())
        asyncio.run(p.publish_heart_rate(112))
        char, value = p.device.notify_subscribers.call_args.args
        self.assertIs(char, p._hr_measurement)
        self.assertEqual(value, bytes([0x06, 112]))  # 8-bit bpm, sensor contact detected
        self.assertEqual(p.hr_updates_sent, 0)  # nobody subscribed yet
        p._hr_connections.add(0x19)
        asyncio.run(p.publish_heart_rate(113))
        self.assertEqual(p.hr_updates_sent, 1)
        p.device.notify_subscribers.reset_mock()
        asyncio.run(p.publish_heart_rate(0))  # no reading: nothing sent
        p.device.notify_subscribers.assert_not_called()


class SettingsTest(unittest.TestCase):
    def test_off_by_default_and_named(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            c = config.parse([])
        self.assertFalse(c.heart_rate_sensor)
        self.assertEqual(c.heart_rate_sensor_name, "PiRower HR")
        with mock.patch.dict("os.environ", {"SRB_HEART_RATE_SENSOR": "1"}, clear=True):
            self.assertTrue(config.parse([]).heart_rate_sensor)


if __name__ == "__main__":
    unittest.main()


class StrapSearchTest(unittest.TestCase):
    def test_never_takes_its_own_sensor_for_the_strap(self):
        from smartrow_bridge import heartrate
        own = SimpleNamespace(address="F2:53:52:4F:57:33", name="PiRower HR")
        strap = SimpleNamespace(address="CE:07:DE:2C:F1:D5", name="COROS HEART RATE A5DB5E")
        adv = lambda name: SimpleNamespace(local_name=name, service_uuids=[heartrate.HR_SERVICE_UUID])

        class Scanner:
            def __init__(self, cb, adapter):
                self.cb = cb

            async def __aenter__(self):
                self.cb(own, adv("PiRower HR"))  # the bridge's own sensor is seen first
                self.cb(strap, adv("COROS HEART RATE A5DB5E"))
                return self

            async def __aexit__(self, *a):
                return False

        async def find():
            link = heartrate.HeartRateLink("hci0", "auto", asyncio.Lock(), on_reading=lambda b: None,
                                           exclude_addresses=("f2:53:52:4f:57:33",))
            with mock.patch.object(heartrate, "BleakScanner", Scanner):
                return await link._find()

        self.assertIs(asyncio.run(find()), strap)


class ViewsByDeviceTest(unittest.TestCase):
    def test_hr_device_shows_only_heart_rate_and_the_others_never_do(self):
        from smartrow_bridge import gatt_views
        p = peripheral()
        services = p._build_services()
        handle = 1
        for s in services:  # number them as Bumble would
            s.handle = handle
            handle += 1 + 2 * len(s.characteristics)
            s.end_group_handle = handle - 1
        p.device = SimpleNamespace(gatt_server=object())
        with mock.patch.object(gatt_views, "install") as install:
            p._install_views(services)
        hidden = install.call_args.args[1]
        hr = next(s for s in services if "180D" in str(s.uuid).upper())
        ftms = next(s for s in services if "1826" in str(s.uuid).upper())
        conn = lambda own: SimpleNamespace(self_address=own, peer_address="5D:33:26:B2:E8:A6")
        clone = set().union(*(gatt_views.handles(s) for s in services if s is not hr and s is not ftms))
        to_hr, to_rower = hidden(conn("F2:53:52:4F:57:33/P")), hidden(conn("F2:53:52:4F:57:32/P"))
        to_app = hidden(conn("F2:53:52:4F:57:31/P"))
        self.assertEqual(to_hr, gatt_views.handles(ftms) | clone)  # PiRower HR: heart rate only
        self.assertEqual(to_rower, gatt_views.handles(hr) | clone)  # PiRower: FTMS only, never the pulley's copy
        self.assertEqual(to_app, gatt_views.handles(hr) | gatt_views.handles(ftms))  # the SmartRow app: the copy only
        self.assertTrue(clone)
        self.assertEqual(hidden(conn("AA:BB:CC:DD:EE:FF/P")), gatt_views.handles(hr))  # not ours: as before
        p._legacy_advertising = True  # one combined advertisement: everything shows
        self.assertEqual(hidden(conn("F2:53:52:4F:57:31/P")), set())

    def test_device_information_shows_on_every_device(self):
        from smartrow_bridge import gatt_views
        from smartrow_bridge.gatt_spec import CharSpec, ServiceSpec
        dis = ServiceSpec("0000180a-0000-1000-8000-00805f9b34fb",
                          [CharSpec("00002a29-0000-1000-8000-00805f9b34fb", 0x20, frozenset({"read"}))])
        p = peripheral(services=pulley_services() + [dis])
        services = p._build_services()
        handle = 1
        for s in services:
            s.handle = handle
            handle += 1 + 2 * len(s.characteristics)
            s.end_group_handle = handle - 1
        p.device = SimpleNamespace(gatt_server=object())
        with mock.patch.object(gatt_views, "install") as install:
            p._install_views(services)
        hidden = install.call_args.args[1]
        info = next(s for s in services if "180A" in str(s.uuid).upper())
        conn = lambda own: SimpleNamespace(self_address=own)  # noqa: E731
        for own in ("F2:53:52:4F:57:31/P", "F2:53:52:4F:57:32/P", "F2:53:52:4F:57:33/P"):
            self.assertFalse(gatt_views.handles(info) & hidden(conn(own)), own)

    def test_only_the_smartrow_address_counts_as_the_smartrow_app(self):
        p = peripheral()
        p._build_services()
        conn = lambda own, h: SimpleNamespace(self_address=own, peer_address="5D:33:26:B2:E8:A6", handle=h)  # noqa: E731
        fitness_app, smartrow_app = conn("F2:53:52:4F:57:32/P", 0x40), conn("F2:53:52:4F:57:31/P", 0x41)
        writes = []
        p.on_clone_write = lambda handle, value: writes.append(value)
        with self.assertLogs("smartrow_bridge.peripheral", "INFO"):
            p._on_clone_subscription(fitness_app, True, False)
        self.assertFalse(p.tablet_connected)  # the bridge goes on driving the pulley
        writable = next(c for c in p._clone_by_handle.values()
                        if c.properties & (c.Properties.WRITE | c.Properties.WRITE_WITHOUT_RESPONSE))
        writable.value.write(fitness_app, b"$")  # the on_write the copy was built with
        self.assertEqual((writes, p.tablet_connected), ([], False))
        p._on_clone_subscription(smartrow_app, True, False)
        writable.value.write(smartrow_app, b"$")
        self.assertEqual((writes, p.tablet_connected), ([b"$"], True))
        p._on_clone_subscription(smartrow_app, False, False)
        p._tablet_connections.clear()
        p._legacy_advertising = True  # one advertisement: any connection may be the app
        p._on_clone_subscription(fitness_app, True, False)
        self.assertTrue(p.tablet_connected)

    def test_views_without_the_hr_sensor(self):
        from smartrow_bridge import gatt_views
        p = peripheral()
        p.hr_sensor = None
        services = p._build_services()
        handle = 1
        for s in services:
            s.handle = handle
            handle += 1 + 2 * len(s.characteristics)
            s.end_group_handle = handle - 1
        p.device = SimpleNamespace(gatt_server=object())
        with mock.patch.object(gatt_views, "install") as install:
            p._install_views(services)
        hidden = install.call_args.args[1]
        ftms = next(s for s in services if "1826" in str(s.uuid).upper())
        conn = lambda own: SimpleNamespace(self_address=own)  # noqa: E731
        self.assertEqual(hidden(conn("F2:53:52:4F:57:31/P")), gatt_views.handles(ftms))
        self.assertTrue(hidden(conn("F2:53:52:4F:57:32/P")))  # PiRower: the copy hidden


class FtmsResetTest(unittest.TestCase):
    """An app's Reset (FTMS control point 0x01) zeroes what it is sent, and the machine status says so."""

    def test_totals_count_from_the_reset(self):
        from smartrow_bridge import ftms
        from smartrow_bridge.protocol import RowingMetrics
        t = ftms.Totals()
        m = RowingMetrics(distance_m=1500, stroke_count=150, elapsed_s=360, power_w=120, avg_power_w=110,
                          avg_pace_s_per_500m=120, stroke_rate_spm=20)
        self.assertIs(t.view(m), m)  # no reset yet: the pulley's own totals
        t.reset(m)
        out = t.view(RowingMetrics(distance_m=1600, stroke_count=160, elapsed_s=390, power_w=150, stroke_rate_spm=22))
        self.assertEqual((out.distance_m, out.stroke_count, out.elapsed_s), (100, 10, 30))
        self.assertEqual(out.avg_pace_s_per_500m, 150)  # 30 s for 100 m
        self.assertEqual(out.avg_power_w, 150)  # the one stroke since
        self.assertEqual((out.power_w, out.stroke_rate_spm), (150, 22))  # live values pass through
        self.assertEqual(m.distance_m, 1500)  # the coach's metrics are not touched
        # the pulley starts over with no fitness app following: its totals again
        fresh = RowingMetrics(distance_m=20, stroke_count=2, elapsed_s=8)
        self.assertIs(t.view(fresh), fresh)
        self.assertFalse(t.active)

    def test_totals_carry_on_when_the_pulley_starts_over_under_a_following_app(self):
        from smartrow_bridge import ftms
        from smartrow_bridge.protocol import RowingMetrics
        t = ftms.Totals()
        before = RowingMetrics(distance_m=3000, stroke_count=300, elapsed_s=720, avg_power_w=120, power_w=125)
        self.assertIs(t.view(before, carry_over=True), before)  # nothing to adjust yet
        # let go of while idle, woken again: the pulley counts from 0
        out = t.view(RowingMetrics(distance_m=12, stroke_count=1, elapsed_s=4, power_w=100), carry_over=True)
        self.assertEqual((out.distance_m, out.stroke_count, out.elapsed_s), (3012, 301, 724))
        self.assertAlmostEqual(out.avg_power_w, (120 * 300 + 100) / 301, places=3)
        out = t.view(RowingMetrics(distance_m=40, stroke_count=4, elapsed_s=13, power_w=110), carry_over=True)
        self.assertEqual((out.distance_m, out.stroke_count, out.elapsed_s), (3040, 304, 733))
        # without an app following, a start-over passes straight through
        t2 = ftms.Totals()
        t2.view(before)
        fresh = RowingMetrics(distance_m=12, stroke_count=1, elapsed_s=4)
        self.assertIs(t2.view(fresh), fresh)

    def test_fields_that_start_over_one_at_a_time_are_each_carried_once(self):
        """Distance comes with every record, elapsed with 'a', strokes with 'd': after a restart the
        FTMS tick can see distance at 0 while elapsed and strokes are still the old ones."""
        from smartrow_bridge import ftms
        from smartrow_bridge.protocol import RowingMetrics
        t = ftms.Totals()
        t.view(RowingMetrics(distance_m=1000, stroke_count=300, elapsed_s=600, avg_power_w=120, power_w=120),
               carry_over=True)
        out = t.view(RowingMetrics(distance_m=0, stroke_count=300, elapsed_s=600, power_w=0), carry_over=True)
        self.assertEqual((out.distance_m, out.stroke_count, out.elapsed_s), (1000, 300, 600))
        self.assertAlmostEqual(out.avg_power_w, 120)  # no 0 W stroke counted
        out = t.view(RowingMetrics(distance_m=3, stroke_count=300, elapsed_s=1, power_w=0), carry_over=True)
        self.assertEqual((out.distance_m, out.stroke_count, out.elapsed_s), (1003, 300, 601))
        out = t.view(RowingMetrics(distance_m=8, stroke_count=1, elapsed_s=3, power_w=100), carry_over=True)
        self.assertEqual((out.distance_m, out.stroke_count, out.elapsed_s), (1008, 301, 603))
        self.assertAlmostEqual(out.avg_power_w, (120 * 300 + 100) / 301, places=3)

    def test_a_reset_ends_when_the_app_leaves(self):
        from smartrow_bridge import ftms
        from smartrow_bridge.protocol import RowingMetrics
        t = ftms.Totals()
        t.view(RowingMetrics(distance_m=1000, stroke_count=100, elapsed_s=300), carry_over=True)
        t.reset(RowingMetrics(distance_m=1000, stroke_count=100, elapsed_s=300))
        out = t.view(RowingMetrics(distance_m=1100, stroke_count=110, elapsed_s=330), carry_over=True)
        self.assertEqual(out.distance_m, 100)
        m = RowingMetrics(distance_m=1150, stroke_count=115, elapsed_s=345)
        self.assertEqual(t.view(m, carry_over=False).distance_m, 150)  # dropped for a moment: kept
        self.assertEqual(t.view(m, carry_over=True).distance_m, 150)  # back within the grace
        with mock.patch.object(ftms, "LEAVE_GRACE_S", 0.0):
            m = RowingMetrics(distance_m=1200, stroke_count=120, elapsed_s=360)
            t.view(m, carry_over=False)  # the app left ...
            self.assertIs(t.view(m, carry_over=False), m)  # ... and stayed away: the pulley's own
        m = RowingMetrics(distance_m=1300, stroke_count=130, elapsed_s=390)
        self.assertIs(t.view(m, carry_over=True), m)  # the next app gets the pulley's own

    def test_reset_at_the_start(self):
        from smartrow_bridge import ftms
        from smartrow_bridge.protocol import RowingMetrics
        t = ftms.Totals()
        t.reset(RowingMetrics())
        out = t.view(RowingMetrics(distance_m=10, stroke_count=1, elapsed_s=3, power_w=90))
        self.assertEqual((out.distance_m, out.stroke_count, out.avg_power_w), (10, 1, 90))

    def test_machine_status_after_each_request(self):
        from smartrow_bridge import ftms
        self.assertEqual(ftms.machine_status(b"\x01"), b"\x01")  # reset
        self.assertEqual(ftms.machine_status(b"\x07"), b"\x04")  # started
        self.assertEqual(ftms.machine_status(b"\x08\x02"), b"\x02\x02")  # paused
        self.assertEqual(ftms.machine_status(b"\x08"), b"\x02\x01")  # stopped
        self.assertIsNone(ftms.machine_status(b"\x00"))  # request control: nothing changes
        self.assertIsNone(ftms.machine_status(b""))
        self.assertEqual(ftms.control_point_response(b"\x01"), b"\x80\x01\x01")
        self.assertEqual(ftms.control_point_response(b"\x05\x10"), b"\x80\x05\x02")  # not supported

    def test_peripheral_resets_and_answers(self):
        from smartrow_bridge.protocol import RowingMetrics
        p = peripheral()
        p._build_services()
        sent = []

        class Device:
            async def indicate_subscriber(self, conn, char, value):
                sent.append(("indicate", char, value))

            async def notify_subscribers(self, char, value):
                sent.append(("notify", char, value))

        p.device = Device()
        conn = SimpleNamespace(peer_address="5D:33:26:B2:E8:A6", handle=0x40)

        async def go():
            await p.publish_rower_data(RowingMetrics(distance_m=800, stroke_count=80, elapsed_s=200))
            with self.assertLogs("smartrow_bridge.peripheral", "INFO"):
                p._on_control_point(conn, b"\x01")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await p.publish_rower_data(RowingMetrics(distance_m=850, stroke_count=85, elapsed_s=215))

        asyncio.run(go())
        self.assertEqual(sent[1][0], "indicate")
        self.assertEqual(sent[1][2], b"\x80\x01\x01")
        self.assertEqual(sent[2][1:], (p._machine_status, b"\x01"))
        from smartrow_bridge import ftms
        self.assertEqual(sent[-1][2], ftms.encode_rower_data(RowingMetrics(
            distance_m=50, stroke_count=5, elapsed_s=15, avg_pace_s_per_500m=150)))
        self.assertFalse(p._background)  # finished tasks aren't kept


class StrapNotifyFailsTest(unittest.TestCase):
    def test_the_strap_is_let_go_if_subscribing_fails(self):
        from smartrow_bridge import heartrate
        clients = []

        class Client:
            def __init__(self, device, adapter, timeout, disconnected_callback):
                self.is_connected = False
                self.disconnected = False
                clients.append(self)

            async def connect(self):
                self.is_connected = True

            async def start_notify(self, uuid, cb):
                raise RuntimeError("BlueZ said no")

            async def disconnect(self):
                self.disconnected = True
                self.is_connected = False

        link = heartrate.HeartRateLink("hci0", "auto", asyncio.Lock(), on_reading=lambda b: None)

        async def find():
            return SimpleNamespace(address="aa:bb:cc:dd:ee:ff")

        link._find = find

        async def go():
            task = asyncio.create_task(link._run())
            for _ in range(50):
                await asyncio.sleep(0.01)
                if clients:
                    break
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        with mock.patch.object(heartrate, "BleakClient", Client), mock.patch.object(heartrate, "SCAN_PAUSE_S", 5):
            with self.assertLogs("smartrow_bridge.heartrate", "WARNING"):
                asyncio.run(go())
        self.assertTrue(clients and clients[0].disconnected)

import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from smartrow_bridge import seat, sessions
from smartrow_bridge.protocol import RowingMetrics


def frame(cm: int, strength: int = 3600, temp_c: float = 36.0) -> bytes:
    raw = int((temp_c + 256) * 8)
    f = bytes([0x59, 0x59, cm & 0xFF, cm >> 8, strength & 0xFF, strength >> 8, raw & 0xFF, raw >> 8])
    return f + bytes([sum(f) & 0xFF])


class FakePort:
    """A serial port sending the given bytes, then nothing (or failing, like an unplugged adapter)."""

    def __init__(self, data: bytes, then_fail: bool = False) -> None:
        self.data = data
        self.then_fail = then_fail
        self.closed = False

    @property
    def in_waiting(self) -> int:
        return len(self.data)

    def read(self, n: int) -> bytes:
        if not self.data:
            if self.then_fail:
                raise OSError("device disconnected")
            time.sleep(0.005)
            return b""
        out, self.data = self.data[:n], self.data[n:]
        return out

    def close(self) -> None:
        self.closed = True


class ParserTest(unittest.TestCase):
    def test_frames_split_anywhere_with_noise_and_bad_checksums(self):
        bad = bytearray(frame(10))
        bad[8] ^= 1
        stream = b"\x00\x59" + frame(57) + b"\x59\x59\x01" + frame(300, 50) + bytes(bad) + frame(120, 65535)
        p = seat.FrameParser()
        out = []
        for i in range(len(stream)):  # one byte at a time
            out += p.feed(stream[i:i + 1])
        self.assertEqual(out, [(57, 3600), (300, 50), (120, 65535)])
        self.assertGreaterEqual(p.bad_checksum, 1)
        self.assertTrue(seat.good(57, 3600))
        self.assertFalse(seat.good(300, 50))  # weak
        self.assertFalse(seat.good(120, 65535))  # saturated


class SensorTest(unittest.TestCase):
    def wait_for(self, check, timeout=3.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.01)
        return False

    def test_finds_the_lidar_and_leaves_other_ports_alone(self):
        ports = {"/dev/serial/by-id/usb-0000_modem": FakePort(b"hello modem\r\n" * 20),
                 "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0":
                     FakePort(b"".join(frame(cm) for cm in range(34, 120)))}
        opened = []

        def opener(p):
            opened.append(p)
            return ports[p]

        s = seat.SeatSensor("auto", opener=opener, ports=lambda: sorted(ports))
        with mock.patch.object(seat, "PROBE_S", 0.2):
            s.start()
            self.assertTrue(self.wait_for(lambda: s.latest() is not None and s.latest()[2] == 119))
            s.stop()
        self.assertIn("/dev/serial/by-id/usb-0000_modem", s._ignored)
        self.assertNotIn("/dev/serial/by-id/usb-0000_modem", opened)  # not an adapter: never opened
        readings = s.since(0)
        cms = [r[2] for r in readings]
        self.assertEqual(cms, sorted(cms))  # in order
        self.assertEqual(cms[-1], 119)
        self.assertEqual([r[0] for r in readings], list(range(readings[0][0], s.seq + 1)))

    def test_unplugged_then_looked_for_again(self):
        opened = []

        def opener(port):
            opened.append(port)
            return FakePort(b"".join(frame(50) for _ in range(10)), then_fail=True)

        s = seat.SeatSensor("/dev/ttyUSB0", opener=opener)
        with mock.patch.object(seat, "PROBE_S", 0.2):
            s._stop.wait = lambda t: s._stop.is_set()  # no pauses between attempts
            s.start()
            self.assertTrue(self.wait_for(lambda: len(opened) >= 2))
            s.stop()

    def test_a_port_that_answers_but_isnt_a_lidar_is_closed_and_left_alone(self):
        ports = {"/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A1-if00-port0": FakePort(b"GPS $GPGGA\r\n" * 50)}
        s = seat.SeatSensor("auto", opener=lambda p: ports[p], ports=lambda: sorted(ports))
        with mock.patch.object(seat, "PROBE_S", 0.1):
            s._stop.wait = lambda t: s._stop.is_set() or (s.stop() or True)  # one pass
            s._run()
        port = next(iter(ports))
        self.assertTrue(ports[port].closed)
        self.assertIn(port, s._ignored)

    def test_only_lidar_adapters_are_tried_in_auto(self):
        self.assertTrue(seat.is_adapter("/dev/ttyUSB0", vendor=lambda p: "1a86"))
        self.assertTrue(seat.is_adapter("/dev/ttyUSB0", vendor=lambda p: "10C4".lower()))
        self.assertFalse(seat.is_adapter("/dev/ttyACM0", vendor=lambda p: "2341"))  # an Arduino
        self.assertFalse(seat.is_adapter("/dev/ttyACM0", vendor=lambda p: "04d8"))  # a rower's monitor
        # without a readable vendor id, by the by-id name
        none = lambda p: None  # noqa: E731
        self.assertTrue(seat.is_adapter("/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART-if00-port0", none))
        self.assertTrue(seat.is_adapter("/dev/serial/by-id/usb-Prolific_Technology_Inc._USB-Serial_Controller-if00", none))
        self.assertFalse(seat.is_adapter("/dev/serial/by-id/usb-Dynastream_ANT_USB-m_Stick_123-if00-port0", none))
        self.assertFalse(seat.is_adapter("/dev/serial/by-id/usb-Arduino__www.arduino.cc__0043-if00", none))
        # a port named in the setting is used whatever it is
        s = seat.SeatSensor("/dev/ttyACM0", adapter=lambda p: False)
        self.assertEqual(s._candidates(), ["/dev/ttyACM0"])

    def test_usb_vendor_from_sysfs(self):
        import tempfile
        root = tempfile.mkdtemp()
        dev = os.path.join(root, "devices", "usb1", "1-1", "1-1:1.0", "ttyUSB0")
        os.makedirs(dev)
        with open(os.path.join(root, "devices", "usb1", "1-1", "idVendor"), "w") as fh:
            fh.write("1a86\n")
        real = os.path.realpath
        with mock.patch.object(seat.os.path, "realpath",
                               lambda p: dev if p.startswith("/sys/class/tty/") else real(p)):
            self.assertEqual(seat.usb_vendor("/dev/ttyUSB0"), "1a86")
        self.assertIsNone(seat.usb_vendor("/dev/does-not-exist-xyz"))

    def test_opened_with_dtr_and_rts_low(self):
        calls = []

        class FakeSerial:
            def __setattr__(self, k, v):
                calls.append((k, v))
                object.__setattr__(self, k, v)

            def open(self):
                calls.append(("open", None))

        fake = mock.MagicMock()
        fake.Serial = FakeSerial
        with mock.patch.dict("sys.modules", {"serial": fake}):
            seat._open_serial("/dev/ttyUSB0")
        names = [k for k, _ in calls]
        self.assertLess(names.index("dtr"), names.index("open"))
        self.assertLess(names.index("rts"), names.index("open"))
        self.assertIn(("dtr", False), calls)
        self.assertIn(("rts", False), calls)

    def test_a_stalled_port_is_reopened(self):
        """A USB link that stops sending without an error: closed and opened again after SILENT_S."""
        opened = []

        def opener(port):
            opened.append(port)
            return FakePort(b"".join(frame(50 + len(opened)) for _ in range(30)))  # then silence, no error

        s = seat.SeatSensor("/dev/ttyUSB0", opener=opener)
        with mock.patch.object(seat, "PROBE_S", 0.2), mock.patch.object(seat, "SILENT_S", 0.1), \
                mock.patch.object(seat, "REOPEN_S", 0.0), mock.patch.object(seat, "PROBE_FRAMES", 1):
            s.start()
            self.assertTrue(self.wait_for(lambda: len(opened) >= 3 and s.latest() is not None))
            s.stop()
        self.assertGreaterEqual(s.reopened, 2)
        self.assertEqual(set(opened), {"/dev/ttyUSB0"})

    def test_a_long_stall_in_auto_keeps_the_lidar(self):
        """In auto, a lidar that stays silent through the reopen's probe is tried again, not left alone."""
        opened = []

        def opener(port):
            opened.append(port)
            if len(opened) in (2, 3):
                return FakePort(b"")  # still stalled at the reopen and at the next try
            return FakePort(b"".join(frame(60) for _ in range(30)))

        s = seat.SeatSensor("auto", opener=opener, ports=lambda: ["/dev/ttyUSB0"], adapter=lambda p: True)
        with mock.patch.object(seat, "PROBE_S", 0.05), mock.patch.object(seat, "SILENT_S", 0.1), \
                mock.patch.object(seat, "REOPEN_S", 0.0), mock.patch.object(seat, "RETRY_S", 0.05), \
                mock.patch.object(seat, "PROBE_FRAMES", 1):
            s.start()
            self.assertTrue(self.wait_for(lambda: len(opened) >= 4))
            s.stop()
        self.assertNotIn("/dev/ttyUSB0", s._ignored)

    def test_a_stalled_lidar_in_auto_is_tried_first_again(self):
        s = seat.SeatSensor("auto", ports=lambda: ["/dev/a", "/dev/b"], adapter=lambda p: True)
        s._first = "/dev/b"
        self.assertEqual(s._candidates(), ["/dev/b", "/dev/a"])

    def test_nothing_there(self):
        s = seat.SeatSensor("auto", opener=lambda p: None, ports=lambda: [])
        self.assertEqual(s._candidates(), [])
        self.assertFalse(s.connected)
        self.assertIsNone(s.latest())


class WriterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.sensor = seat.SeatSensor("off")
        self.writer = seat.SeatWriter(str(self.dir), self.sensor)

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, mono: float, cm: int, strength: int = 3600):
        self.sensor.seq += 1
        self.sensor.readings.append((self.sensor.seq, mono, cm, strength))

    def rows(self, session: str) -> list[list[str]]:
        lines = self.writer.path(session).read_text().splitlines()
        self.assertEqual(lines[0], "t,cm,strength")
        return [line.split(",") for line in lines[1:]]

    def test_only_from_just_before_the_first_stroke_and_appended(self):
        for i in range(100):  # 10 s of readings before the first stroke at t0 = 1010
            self.add(1000 + i * 0.1, 118)
        t0 = 1010.0
        self.assertEqual(self.writer.update(None), 0)  # no session yet
        self.assertEqual(self.writer.update(("2026-11-07T1430", t0)), 50)  # the last LEAD_S only
        self.assertEqual(self.writer.update(("2026-11-07T1430", t0)), 0)  # nothing new
        self.add(1010.5, 40)
        self.assertEqual(self.writer.update(("2026-11-07T1430", t0)), 1)
        rows = self.rows("2026-11-07T1430")
        self.assertEqual(len(rows), 51)
        self.assertAlmostEqual(float(rows[0][0]), -5.0, places=3)
        self.assertEqual(rows[-1], ["0.500", "40", "3600"])
        self.assertEqual(stat.S_IMODE(os.stat(self.writer.path("2026-11-07T1430")).st_mode), 0o644)

    def test_a_session_that_comes_back_is_not_written_twice(self):
        self.add(1000.0, 100)
        self.writer.update(("2026-11-07T1430", 1000.0))
        self.writer.update(None)  # e.g. between sessions
        self.add(1001.0, 90)
        self.writer.update(("2026-11-07T1430", 1000.0))
        self.assertEqual([r[1] for r in self.rows("2026-11-07T1430")], ["100", "90"])

    def test_old_seat_files_are_pruned(self):
        for i in range(seat.SEAT_KEEP + 3):
            (self.dir / f"2026-01-01T{i:04d}.seat.csv").write_text("t,cm,strength\n")
        self.add(1000.0, 100)
        self.writer.update(("2026-11-07T1430", 1000.0))
        files = sorted(self.dir.glob("*.seat.csv"))
        self.assertEqual(len(files), seat.SEAT_KEEP + 1)  # the newest SEAT_KEEP before it, and it
        self.assertEqual(files[-1].name, "2026-11-07T1430.seat.csv")


class WithRecorderTest(unittest.TestCase):
    def test_seat_file_follows_the_session_and_goes_when_it_is_discarded(self):
        from tests.test_sessions import saturday
        r = saturday()
        with tempfile.TemporaryDirectory() as tmp:
            rec = sessions.SessionRecorder(tmp, r.coach)
            self.assertIsNone(rec.current())  # nothing saved yet
            rec.update(RowingMetrics(distance_m=6000), mono_now=r.t, wall_now=1_800_000_000.0)
            session, t0 = rec.current()
            self.assertEqual(t0, r.coach.stroke_log[0][0])
            strokes = json.loads((Path(tmp) / f"{session}.strokes.json").read_text())
            self.assertEqual(strokes["rows"][0][0], 0)  # the strokes file's t = 0 is t0 too
            sensor = seat.SeatSensor("off")
            sensor.seq = 1
            sensor.readings.append((1, t0 + 2.0, 60, 3600))
            writer = seat.SeatWriter(tmp, sensor)
            writer.update(rec.current())
            self.assertTrue((Path(tmp) / f"{session}.seat.csv").exists())
            rec.discard()
            self.assertIsNone(rec.current())
            self.assertFalse((Path(tmp) / f"{session}.seat.csv").exists())
            self.assertEqual(writer.update(rec.current()), 0)


if __name__ == "__main__":
    unittest.main()

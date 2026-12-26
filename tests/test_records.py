import contextlib
import io
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from smartrow_bridge import config, protocol, records, sessions

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))


def packet(body: bytes) -> bytes:
    """A 17-byte record with a valid checksum, as the pulley sends it."""
    assert len(body) == 14
    return body + f"{sum(body) & 0xFF:02X}".encode() + b"\r"


class RecordLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.log = records.RecordLog(size=1000)
        self.writer = records.RecordWriter(str(self.dir), self.log)

    def tearDown(self):
        self.tmp.cleanup()

    def lines(self, session):
        text = self.writer.path(session).read_text().splitlines()
        self.assertEqual(text[0], "t,hex")
        return [ln.split(",") for ln in text[1:]]

    def test_bytes_kept_exactly_and_timed_from_the_first_stroke(self):
        raw = packet(b"c00099 97  778")
        for i in range(100):  # 10 s before the first stroke at 1010
            self.log.add(raw, 1000 + i * 0.1)
        self.assertEqual(self.writer.update(None), 0)
        self.assertEqual(self.writer.update(("2026-12-26T0700", 1010.0)), 50)  # the last LEAD_S only
        self.assertEqual(self.writer.update(("2026-12-26T0700", 1010.0)), 0)
        self.log.add(b"\x00\xffodd", 1010.5)  # anything the pulley sends, even odd bytes
        self.assertEqual(self.writer.update(("2026-12-26T0700", 1010.0)), 1)
        rows = self.lines("2026-12-26T0700")
        self.assertEqual(rows[0], ["-5.000", raw.hex()])
        self.assertEqual(bytes.fromhex(rows[-1][1]), b"\x00\xffodd")
        self.assertEqual(rows[-1][0], "0.500")

    def test_a_copy_is_kept(self):
        data = bytearray(packet(b"c00099 97  778"))
        self.log.add(data, 1.0)
        data[0] = 0
        self.assertEqual(self.log.since(0)[0][2][0:1], b"c")

    def test_next_session_and_back(self):
        self.log.add(b"one", 10.0)
        self.writer.update(("A", 10.0))
        self.log.add(b"two", 20.0)
        self.writer.update(("B", 20.0))
        self.log.add(b"three", 21.0)
        self.writer.update(("A", 10.0))  # the same session again: carries on where it left off
        self.assertEqual([bytes.fromhex(r[1]) for r in self.lines("A")], [b"one", b"two", b"three"])

    def test_unwritable_folder_never_raises(self):
        w = records.RecordWriter(str(self.dir / "missing" / "deeper"), self.log)
        self.log.add(b"x", 1.0)
        with self.assertLogs("smartrow_bridge.records", "WARNING"):
            self.assertEqual(w.update(("A", 1.0)), 0)

    def test_old_files_pruned(self):
        for i in range(records.RECORDS_KEEP + 3):
            (self.dir / f"2026-01-{i:02d}T0000.records.csv").write_text("t,hex\n")
        self.log.add(b"x", 1.0)
        self.writer.update(("2026-12-31T0000", 1.0))
        self.assertEqual(len(list(self.dir.glob("*.records.csv"))), records.RECORDS_KEEP + 1)

    def test_deleted_with_the_session(self):
        (self.dir / "2026-12-26T0700.records.csv").write_text("t,hex\n")
        (self.dir / "2026-12-26T0700.json").write_text("{}")
        sessions.delete(str(self.dir), "2026-12-26T0700")
        self.assertFalse((self.dir / "2026-12-26T0700.records.csv").exists())

    def test_setting(self):
        self.assertTrue(config.parse([]).record_log)
        self.assertFalse(config.parse(["--no-record-log"]).record_log)
        with unittest.mock.patch.dict("os.environ", {"SRB_RECORD_LOG": "0"}):
            self.assertFalse(config.parse([]).record_log)


class RecordFieldsToolTest(unittest.TestCase):
    def test_splits_and_f_field(self):
        tmp = Path(tempfile.mkdtemp())
        lines = ["t,hex"]
        t = 0.0
        for i in range(120):  # a minute of records at 0.5 s: f every second, rising with c power
            w = 80 + i
            lines.append(f"{t:.3f},{packet(f'c00{100 + i:03d}{w:3d}  {w * 10:4d}'.encode()[:14]).hex()}")
            if i % 2 == 0:
                lines.append(f"{t + 0.33:.3f},{packet(f'f00{100 + i:03d}---00 {15 + i // 30:02d}'.encode()).hex()}")
            t += 0.5
        lines.append(f"{t:.3f},{packet(b'a0020000058,17').hex()}")
        lines.append(f"{t:.3f},{b'KEYLOCK'.hex()}")
        path = tmp / "s.records.csv"
        path.write_text("\n".join(lines) + "\n")
        import record_fields
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.object(
                sys, "argv", ["record_fields.py", str(path), "--csv", str(tmp / "f.csv")]):
            record_fields.main()
        text = out.getvalue()
        self.assertIn("200 m 0:58.17", text)
        self.assertIn("'KEYLOCK'", text)
        self.assertIn("range 15-18", text)
        self.assertIn("power, last 5 s", text)
        self.assertTrue((tmp / "f.csv").read_text().startswith("t,f,w5"))

    def test_checksum_helper_matches_the_parser(self):
        p = packet(b"c00099 97  778")
        self.assertTrue(protocol.checksum_ok(p))


if __name__ == "__main__":
    unittest.main()


class BridgeRecordsTest(unittest.TestCase):
    def test_bridge_logs_a_copy_after_forwarding(self):
        from smartrow_bridge import bridge
        with tempfile.TemporaryDirectory() as d:
            b = bridge.Bridge(config.parse(["--coach", "--session-dir", d, "--status-file", f"{d}/status.json",
                                            "--seat-sensor", "off"]))
            self.assertIsNotNone(b.records)
            sent = []

            class Peripheral:
                tablet_connected = True

                def forward_notification(self, handle, data):
                    sent.append(bytes(data))

            b.peripheral = Peripheral()
            raw = packet(b"c00099 97  778")
            b._on_notify(protocol.NOTIFY_CHAR_UUID, 0x10, raw)
            self.assertEqual(sent, [raw])  # forwarded unchanged
            self.assertEqual(b.records.since(0)[0][2], raw)
            b._on_notify("00002a37-0000-1000-8000-00805f9b34fb", 0x20, b"\x00\x50")  # not the pulley's
            self.assertEqual(len(b.records.since(0)), 1)

    def test_off(self):
        from smartrow_bridge import bridge
        with tempfile.TemporaryDirectory() as d:
            b = bridge.Bridge(config.parse(["--coach", "--session-dir", d, "--status-file", f"{d}/status.json",
                                            "--seat-sensor", "off", "--no-record-log"]))
            self.assertIsNone(b.records)
            self.assertIsNone(b.record_writer)

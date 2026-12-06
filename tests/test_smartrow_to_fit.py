import tempfile
import unittest
from pathlib import Path

import fitdecode

from tests.test_web import write_export
from tools import smartrow_to_fit


class ConvertTest(unittest.TestCase):
    def test_a_smartrow_export_becomes_a_standard_fit(self):
        with tempfile.TemporaryDirectory() as tmp:
            export, out = Path(tmp, "row.csv"), Path(tmp, "row.fit")
            write_export(export)
            done = smartrow_to_fit.convert(export, out, ftp=150)
            with fitdecode.FitReader(str(out), check_crc=fitdecode.CrcCheck.RAISE) as fr:
                msgs = [m for m in fr if isinstance(m, fitdecode.FitDataMessage)]
        records = [{f.name: f.value for f in m.fields} for m in msgs if m.name == "record"]
        laps = [{f.name: f.value for f in m.fields} for m in msgs if m.name == "lap"]
        app = next({f.name: f.value for f in m.fields} for m in msgs if m.name == "developer_data_id")
        self.assertEqual(done["strokes"], 101)
        self.assertEqual(len(records), 101)
        self.assertEqual(bytes(app["application_id"]).hex(), "89e861586d475c989d467d29437f27b9")
        self.assertEqual(records[30]["DriveLength"], 1150)  # 115 cm
        self.assertIn("HandleForceCurve", records[30])
        self.assertIn("interval", [lap.get("intensity") for lap in laps])  # the 1-minute effort as a lap


if __name__ == "__main__":
    unittest.main()

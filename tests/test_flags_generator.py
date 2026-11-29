import csv
import json
import tempfile
import unittest
from pathlib import Path

from helper.flags_generator import generate_flags


class FlagsGeneratorTests(unittest.TestCase):
    def test_consolidates_duplicate_and_multidetector_events(self):
        anomalies = {"anomalies": [
            {"station_id": "S01", "channel": "temp_c", "start_utc": "2025-01-01 00:00", "end_utc": "2025-01-01 00:00", "anomaly_type": "PHYSICAL_RANGE_VIOLATION", "affected_records": [2], "evidence": {"observations": [{"violated_threshold": {"threshold": 60}}]}},
            {"station_id": "S01", "channel": "temp_c", "start_utc": "2025-01-01 00:00", "end_utc": "2025-01-01 00:00", "anomaly_type": "SPIKE", "affected_records": [2], "evidence": {}},
            {"station_id": "S01", "channel": "temp_c", "start_utc": "2025-01-01 00:10", "end_utc": "2025-01-01 00:10", "anomaly_type": "PHYSICAL_RANGE_VIOLATION", "affected_records": [3], "evidence": {}},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            source = directory / "detected_anomalies.json"
            output = directory / "flags.csv"
            source.write_text(json.dumps(anomalies), encoding="utf-8")
            summary = generate_flags(source, output, {"S01": {"values": {"logger_interval_min": "10"}}})
            with output.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "exclude")
        self.assertEqual(rows[0]["start_utc"], "2025-01-01 00:00")
        self.assertEqual(rows[0]["end_utc"], "2025-01-01 00:10")
        self.assertEqual(summary["multiple_detector_events_consolidated"], 1)

    def test_provisional_range_is_retained_with_keep_action(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            source = directory / "detected_anomalies.json"
            output = directory / "flags.csv"
            source.write_text(json.dumps({"anomalies": [{"station_id": "S01", "channel": "temp_c", "start_utc": "2025-01-01 00:00", "end_utc": "2025-01-01 00:10", "anomaly_type": "SUSPICIOUS_RANGE", "affected_records": [2], "evidence": {}}]}), encoding="utf-8")
            summary = generate_flags(source, output)
            with output.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "keep")
        self.assertEqual(summary["unresolved_detections"], 0)

    def test_unverified_alignment_never_gets_correct_action(self):
        anomaly = {
            "anomalies": [{
                "anomaly_id": "CLOCK-1", "station_id": "S01", "channel": "timestamp_utc",
                "start_utc": "2025-01-01 00:00", "end_utc": "2025-01-01 01:00",
                "anomaly_type": "GPS_CLOCK_OFFSET", "affected_records": [10],
                "gps_source_line_references": [5], "observed_offset_seconds": -3600,
                "evidence": {"persistent": True, "classification": "persistent", "median_offset_seconds": -3600},
            }]
        }
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            source = directory / "detected_anomalies.json"
            output = directory / "flags.csv"
            source.write_text(json.dumps(anomaly), encoding="utf-8")
            generate_flags(source, output, alignment_proposals={"S01": [{"status": "proposed_not_applied", "source_row_number": 10, "offset_seconds": -3600, "supporting_gps_source_lines": [5]}]})
            with output.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual(rows[0]["action"], "keep")


if __name__ == "__main__":
    unittest.main()

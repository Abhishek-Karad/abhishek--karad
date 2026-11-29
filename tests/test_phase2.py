import unittest

from helper.normalizer import normalize_station
from helper.validator import validate_station


def station(records, *, interval="10"):
    return normalize_station({
        "station_id": "T01",
        "metadata": {"values": {
            "station_id": "T01", "lat": "40", "lon": "-105", "elevation_m": "1500",
            "logger_interval_min": interval,
        }},
        "raw_weather_dataset": {
            "columns": ["timestamp_utc", "temp_c", "rh_pct", "pressure_hpa", "wind_kmh", "wind_dir_deg", "rain_mm", "ghi_wm2"],
            "records": [
                {"source_row_number": index + 2, "record_order": index + 1, "values": record}
                for index, record in enumerate(records)
            ],
        },
    })


def reading(timestamp, temp="10", **overrides):
    value = {
        "timestamp_utc": timestamp, "temp_c": temp, "rh_pct": "50", "pressure_hpa": "700",
        "wind_kmh": "2", "wind_dir_deg": "180", "rain_mm": "0", "ghi_wm2": "100",
    }
    value.update(overrides)
    return value


class Phase2Tests(unittest.TestCase):
    def test_normal_observation(self):
        normalized = station([reading("2025-01-01 00:00")])
        self.assertEqual(normalized["records"][0]["values"]["timestamp_utc"], "2025-01-01 00:00")
        self.assertEqual(normalized["normalization_summary"]["invalid_cells"], 0)

    def test_malformed_timestamp_and_missing_numeric_value(self):
        normalized = station([reading("not-a-time", temp="", rh_pct="abc")])
        record = normalized["records"][0]
        self.assertIsNone(record["values"]["timestamp_utc"])
        self.assertIsNone(record["values"]["temp_c"])
        kinds = {item["kind"] for item in record["normalization_issues"]}
        self.assertEqual(kinds, {"malformed_timestamp", "missing_value", "invalid_numeric"})

    def test_identical_duplicate_records(self):
        normalized = station([reading("2025-01-01 00:00"), reading("2025-01-01 00:00")])
        anomalies, summary = validate_station(normalized)
        self.assertEqual(summary["duplicate_timestamps"], 1)
        self.assertEqual(summary["duplicate_rows_in_groups"], 2)
        self.assertEqual(summary["extra_duplicate_rows"], 1)
        self.assertTrue(any(anomaly["anomaly_type"] == "DUPLICATE_IDENTICAL" for anomaly in anomalies))

    def test_conflicting_duplicate_records(self):
        normalized = station([reading("2025-01-01 00:00", temp="10"), reading("2025-01-01 00:00", temp="11")])
        anomalies, _ = validate_station(normalized)
        self.assertTrue(any(anomaly["anomaly_type"] == "DUPLICATE_CONFLICTING" for anomaly in anomalies))
        conflict = next(anomaly for anomaly in anomalies if anomaly["anomaly_type"] == "DUPLICATE_CONFLICTING")
        self.assertIn("temp_c", conflict["evidence"]["conflicting_channels"])

    def test_backward_timestamp(self):
        normalized = station([reading("2025-01-01 00:10"), reading("2025-01-01 00:00")])
        anomalies, summary = validate_station(normalized)
        self.assertEqual(summary["non_chronological_transitions"], 1)
        self.assertTrue(any(anomaly["anomaly_type"] == "BACKWARD_TIMESTAMP" for anomaly in anomalies))

    def test_missing_interval(self):
        normalized = station([reading("2025-01-01 00:00"), reading("2025-01-01 00:30")])
        anomalies, summary = validate_station(normalized)
        self.assertEqual(summary["missing_intervals"], 2)
        self.assertEqual(summary["missing_interval_events"], 1)
        self.assertEqual(summary["gap_details"][0]["start_utc"], "2025-01-01 00:10")
        self.assertTrue(any(anomaly["anomaly_type"] == "MISSING_INTERVAL" for anomaly in anomalies))


if __name__ == "__main__":
    unittest.main()

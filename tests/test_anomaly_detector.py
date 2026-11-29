import unittest
from datetime import datetime, timedelta

from helper.anomaly_detector import detect_flatlines, detect_persistent_shifts, detect_spikes


def rec(index, value, channel="temp_c"):
    timestamp = (datetime(2025, 6, 1) + timedelta(minutes=index * 10)).strftime("%Y-%m-%d %H:%M")
    values = {"timestamp_utc": timestamp, channel: value}
    return {"source_row_number": index + 2, "record_order": index + 1, "original_values": dict(values), "values": values}


class TemporalDetectorTests(unittest.TestCase):
    def test_isolated_spike_returns_to_baseline(self):
        records = [rec(0, 10), rec(1, 10), rec(2, 30), rec(3, 10), rec(4, 10)]
        config = {"enabled": {"spike": True}, "spike_delta": 8, "rolling_window": 5, "mad_multiplier": 5}
        events = detect_spikes({"station_id": "T01"}, "temp_c", config, records, 10)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["affected_observations"], 1)
        self.assertTrue(events[0]["evidence"]["candidates"][0]["returned_to_baseline"])

    def test_circular_wind_direction_does_not_treat_north_wrap_as_large_jump(self):
        records = [rec(0, 359, "wind_dir_deg"), rec(1, 1, "wind_dir_deg"), rec(2, 359, "wind_dir_deg"), rec(3, 1, "wind_dir_deg")]
        config = {"enabled": {"spike": True}, "spike_delta": 120, "rolling_window": 3, "mad_multiplier": 5, "circular": True}
        events = detect_spikes({"station_id": "T01"}, "wind_dir_deg", config, records, 10)
        self.assertEqual(events, [])

    def test_daylight_zero_solar_is_a_candidate(self):
        records = [rec(i, 0, "ghi_wm2") for i in range(4)]
        station = {"station_id": "T01", "metadata": {"values": {"lat": "40", "lon": "-105"}}}
        config = {"enabled": {"flatline": True}, "flatline_min_samples": 3, "flatline_tolerance": 0.01, "allow_nighttime_zero": True, "night_solar_elevation_deg": -6}
        events = detect_flatlines(station, "ghi_wm2", config, records, 10)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["evidence"]["daylight_zero_observations"], 4)
        self.assertTrue(events[0]["evidence"]["provisional"])

    def test_sustained_shift_requires_persistence(self):
        records = [rec(i, 10 if i < 6 else 20) for i in range(14)]
        station = {"station_id": "T01", "metadata": {"values": {"logger_interval_min": "10"}}}
        config = {"enabled": {"shift": True}, "shift_window": 3, "shift_min_samples": 3, "shift_min_total_samples": 6, "shift_recovery_samples": 2, "shift_threshold": 5, "shift_mad_multiplier": 3}
        events = detect_persistent_shifts(station, "temp_c", config, records, 10)
        self.assertEqual(len(events), 1)
        self.assertFalse(events[0]["evidence"]["recovery_observed"])


if __name__ == "__main__":
    unittest.main()

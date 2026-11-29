import copy
import unittest

from helper.normalizer import normalize_station
from helper.physical_validator import validate_rules, validate_station_physical


RULES = {
    "channels": {
        "temp_c": "temperature", "rh_pct": "humidity", "pressure_hpa": "pressure",
        "wind_kmh": "wind_speed", "wind_dir_deg": "wind_direction", "rain_mm": "rainfall", "ghi_wm2": "solar_irradiance",
    },
    "temperature": {"min": -42, "max": 60, "enabled": {}},
    "humidity": {"min": 0, "max": 100, "enabled": {}},
    "pressure": {"elevation_aware": True, "pressure_type": "station_level", "tolerance_hpa": 1, "enabled": {}},
    "wind_speed": {"min": 0, "enabled": {}},
    "wind_direction": {"min": 0, "max": 360, "enabled": {}},
    "rainfall": {"min": 0, "enabled": {}},
    "solar_irradiance": {"min": 0, "max": 1400, "enabled": {}},
}


def record(timestamp, **changes):
    values = {"timestamp_utc": timestamp, "temp_c": 10, "rh_pct": 50, "pressure_hpa": 1013.25, "wind_kmh": 2, "wind_dir_deg": 180, "rain_mm": 0, "ghi_wm2": 100}
    values.update(changes)
    return {"source_row_number": len(changes) + 2, "record_order": len(changes) + 1, "original_values": dict(values), "values": values}


def station(records):
    return {"station_id": "T01", "metadata": {"values": {"station_id": "T01", "elevation_m": 0, "logger_interval_min": 10}}, "records": records}


class PhysicalValidatorTests(unittest.TestCase):
    def test_pressure_uses_pressure_hpa_mapping_and_elevation(self):
        test_station = station([record("2025-01-01 00:00", pressure_hpa=900)])
        result = validate_station_physical(test_station, RULES)
        pressure_events = [item for item in result["anomalies"] if item["channel"] == "pressure_hpa"]
        self.assertEqual(len(pressure_events), 1)
        self.assertEqual(pressure_events[0]["anomaly_type"], "SUSPICIOUS_RANGE")
        self.assertEqual(result["pressure_validation"]["status"], "applied")

    def test_consecutive_range_violations_are_consolidated(self):
        test_station = station([record("2025-01-01 00:00", rh_pct=-1), record("2025-01-01 00:10", rh_pct=-2), record("2025-01-01 00:20", rh_pct=50)])
        result = validate_station_physical(test_station, RULES)
        events = [item for item in result["anomalies"] if item["channel"] == "rh_pct"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["affected_records"], [3, 3])
        self.assertEqual(len(events[0]["evidence"]["observations"]), 2)

    def test_invalid_cells_only_exclude_definite_physical_violations(self):
        test_station = station([record("2025-01-01 00:00", rh_pct=-1, temp_c=70)])
        result = validate_station_physical(test_station, RULES)
        self.assertIn((4, "rh_pct"), result["ineligible_cells"])
        self.assertNotIn((4, "temp_c"), result["ineligible_cells"])
        self.assertIn((4, "temp_c"), result["suspicious_cells"])

    def test_invalid_threshold_configuration_is_rejected(self):
        invalid = copy.deepcopy(RULES)
        invalid["temperature"]["min"] = "not-a-number"
        with self.assertRaises(ValueError):
            validate_rules(invalid)


if __name__ == "__main__":
    unittest.main()

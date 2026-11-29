import unittest

from helper.gps_validator import parse_nmea_record, parse_nmea_records, validate_gps_station


def gps_record(line, logger_timestamp, line_number):
    return {
        "source_line_number": line_number,
        "raw_line": f"{logger_timestamp},{line}",
        "logger_timestamp": logger_timestamp,
        "nmea_sentence": line,
    }


class GPSValidatorTests(unittest.TestCase):
    def test_parse_rmc_without_checksum(self):
        parsed = parse_nmea_record(gps_record("$GPRMC,000000.00,A,3953.6752,N,10533.8904,W,0.0,0.0,010325,,,A", "2025-03-01 00:00:01", 1))
        self.assertEqual(parsed["fix_status"], "valid")
        self.assertEqual(parsed["gps_utc_timestamp"], "2025-03-01 00:00:00")
        self.assertAlmostEqual(parsed["latitude"], 39.8945867, places=5)
        self.assertAlmostEqual(parsed["longitude"], -105.56484, places=5)

    def test_bad_checksum_is_not_reliable(self):
        parsed = parse_nmea_record(gps_record("$GPRMC,000000.00,A,3953.6752,N,10533.8904,W,0.0,0.0,010325,,,A*00", "2025-03-01 00:00:01", 1))
        self.assertFalse(parsed["checksum_valid"])
        station = {"station_id": "T01", "metadata": {"values": {"lat": "39.8946", "lon": "-105.5649"}}, "records": [], "gps_records": {"records": [gps_record("$GPRMC,000000.00,A,3953.6752,N,10533.8904,W,0.0,0.0,010325,,,A*00", "2025-03-01 00:00:01", 1)]}}
        result = validate_gps_station(station, {"gps": {}})
        self.assertEqual(result["reliable_fixes"], [])

    def test_gga_uses_rmc_date_across_midnight(self):
        records = [
            gps_record("$GPRMC,235959.00,A,3953.6752,N,10533.8904,W,0.0,0.0,010325,,,A", "2025-03-01 23:59:59", 1),
            gps_record("$GPGGA,000001.00,3953.6752,N,10533.8904,W,1,5,1.9,2910.6,M,-17.0,M,,", "2025-03-02 00:00:01", 2),
        ]
        parsed = parse_nmea_records(records)
        self.assertEqual(parsed[1]["gps_utc_timestamp"], "2025-03-02 00:00:01")
        self.assertEqual(parsed[1]["gps_date_source"], "rmc_date_hint")

    def test_tolerated_clock_delay_is_not_anomaly(self):
        records = [
            gps_record("$GPRMC,000000.00,A,3953.6752,N,10533.8904,W,0.0,0.0,010325,,,A", "2025-03-01 00:00:01", 1),
            gps_record("$GPRMC,010000.00,A,3953.6752,N,10533.8904,W,0.0,0.0,010325,,,A", "2025-03-01 01:00:01", 2),
            gps_record("$GPRMC,020000.00,A,3953.6752,N,10533.8904,W,0.0,0.0,010325,,,A", "2025-03-01 02:00:01", 3),
        ]
        station = {"station_id": "T01", "metadata": {"values": {"lat": "39.8946", "lon": "-105.5649"}}, "records": [], "gps_records": {"records": records}}
        config = {"gps": {"clock_offset_tolerance_seconds": 2, "persistent_clock_min_fixes": 3, "persistent_clock_min_duration_minutes": 0}}
        result = validate_gps_station(station, config)
        self.assertFalse(any(item["anomaly_type"].startswith("GPS_CLOCK_OFFSET") for item in result["anomalies"]))
        self.assertEqual(result["proposed_timestamp_alignment"], [])

    def test_invalid_fix_does_not_affect_weather_rows(self):
        station = {"station_id": "T01", "metadata": {"values": {"lat": "39", "lon": "-105"}}, "records": [{"source_row_number": 2, "values": {"timestamp_utc": "2025-03-01 00:00"}}], "gps_records": {"records": [gps_record("$GPGGA,000000.00,3953.6752,N,10533.8904,W,0,00,99.9,0.0,M,0.0,M,,", "2025-03-01 00:00:01", 1)]}}
        result = validate_gps_station(station, {"gps": {}})
        self.assertEqual(result["proposed_timestamp_alignment"], [])
        self.assertEqual(result["anomalies"][0]["affected_records"], [2])


if __name__ == "__main__":
    unittest.main()

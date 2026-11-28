"""GPS/NMEA validation for station location and logger-clock evidence.

GPS findings are evidence for downstream decisions.  This module never edits
weather timestamps or coordinates and never removes weather observations when
GPS is unavailable or invalid.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import math
import re
from typing import Any


TIMESTAMP_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f")
DEFAULTS = {
    "location_tolerance_m": 250.0,
    "persistent_location_min_fixes": 3,
    "persistent_location_min_duration_minutes": 120.0,
    "clock_offset_tolerance_seconds": 2.0,
    "persistent_clock_min_fixes": 3,
    "persistent_clock_min_duration_minutes": 120.0,
    "weather_association_tolerance_minutes": 10.0,
    "logger_timestamp_is_utc": True,
}


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    for fmt in TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(str(value), fmt)
        except (TypeError, ValueError):
            continue
    return None


def _fmt(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.microsecond:
        return value.isoformat(sep=" ", timespec="microseconds").rstrip("0").rstrip(".")
    if value.second:
        return value.isoformat(sep=" ", timespec="seconds")
    return value.isoformat(sep=" ", timespec="minutes")


def _metadata(station: dict[str, Any]) -> dict[str, Any]:
    metadata = station.get("metadata") or {}
    return metadata.get("values", metadata)


def _float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _coord(value: str, hemisphere: str, degree_digits: int) -> float | None:
    try:
        raw = float(value)
        degrees = int(raw // 100) if degree_digits == 2 else int(raw // 100)
        minutes = raw - degrees * 100
        if not 0 <= minutes < 60:
            return None
        result = degrees + minutes / 60
        if hemisphere in {"S", "W"}:
            result = -result
        if hemisphere not in {"N", "S", "E", "W"}:
            return None
        return result
    except (TypeError, ValueError):
        return None


def _nmea_time(value: str) -> tuple[int, int, int, int]:
    """Parse NMEA hhmmss[.sss] UTC time."""
    match = re.fullmatch(r"(\d{2})(\d{2})(\d{2})(?:\.(\d+))?", value or "")
    if not match:
        raise ValueError("malformed_gps_time")
    hour, minute, second = (int(match.group(index)) for index in range(1, 4))
    microsecond = int(((match.group(4) or "") + "000000")[:6])
    if hour > 23 or minute > 59 or second > 59:
        raise ValueError("invalid_gps_time")
    return hour, minute, second, microsecond


def _checksum(sentence: str) -> tuple[bool | None, str | None]:
    """Return (valid, reason); checksum-less sentences return (None, None)."""
    if "*" not in sentence:
        return None, None
    if not sentence.startswith("$"):
        return False, "missing_dollar_prefix"
    body, supplied = sentence[1:].split("*", 1)
    if not re.fullmatch(r"[0-9A-Fa-f]{2}", supplied[:2]):
        return False, "malformed_checksum"
    calculated = 0
    for character in body:
        calculated ^= ord(character)
    return calculated == int(supplied[:2], 16), "checksum_mismatch" if calculated != int(supplied[:2], 16) else None


def _nmea_datetime(date_text: str, time_text: str) -> datetime:
    hour, minute, second, microsecond = _nmea_time(time_text)
    date = datetime.strptime(date_text, "%Y-%m-%d")
    return date + timedelta(hours=hour, minutes=minute, seconds=second, microseconds=microsecond)


def parse_nmea_record(record: dict[str, Any], date_hint: str | None = None, previous_gps_timestamp: datetime | None = None) -> dict[str, Any]:
    """Parse one loader GPS record while preserving its original sentence."""
    sentence = str(record.get("nmea_sentence") or record.get("raw_line") or "").strip()
    result: dict[str, Any] = {
        "source_line_number": record.get("source_line_number"),
        "raw_line": record.get("raw_line"),
        "nmea_sentence": sentence,
        "logger_timestamp": record.get("logger_timestamp"),
        "sentence_type": None,
        "gps_utc_time": None,
        "gps_utc_date": None,
        "gps_utc_timestamp": None,
        "latitude": None,
        "longitude": None,
        "fix_status": "invalid",
        "fix_quality": None,
        "satellites": None,
        "altitude_m": None,
        "checksum_present": "*" in sentence,
        "checksum_valid": None,
        "parse_errors": [],
    }
    checksum_valid, checksum_error = _checksum(sentence)
    result["checksum_valid"] = checksum_valid
    if checksum_error:
        result["parse_errors"].append(checksum_error)
    if not sentence.startswith("$"):
        result["parse_errors"].append("missing_dollar_prefix")
        return result
    body = sentence[1:].split("*", 1)[0]
    fields = body.split(",")
    result["sentence_type"] = fields[0] if fields else None
    kind = fields[0][-3:] if fields and len(fields[0]) >= 3 else ""
    try:
        if kind == "RMC":
            if len(fields) < 10:
                raise ValueError("malformed_rmc_field_count")
            result["gps_utc_time"] = fields[1] or None
            result["fix_status"] = "valid" if fields[2] == "A" else "invalid"
            result["latitude"] = _coord(fields[3], fields[4], 2)
            result["longitude"] = _coord(fields[5], fields[6], 3)
            result["gps_utc_date"] = fields[9] or None
            if result["gps_utc_date"] and len(result["gps_utc_date"]) == 6:
                day, month, year = int(result["gps_utc_date"][0:2]), int(result["gps_utc_date"][2:4]), int(result["gps_utc_date"][4:6])
                year += 2000 if year < 80 else 1900
                result["gps_utc_date"] = f"{year:04d}-{month:02d}-{day:02d}"
        elif kind == "GGA":
            if len(fields) < 10:
                raise ValueError("malformed_gga_field_count")
            result["gps_utc_time"] = fields[1] or None
            result["latitude"] = _coord(fields[2], fields[3], 2)
            result["longitude"] = _coord(fields[4], fields[5], 3)
            result["fix_quality"] = int(fields[6]) if fields[6] else 0
            result["fix_status"] = "valid" if result["fix_quality"] > 0 else "invalid"
            result["satellites"] = int(fields[7]) if fields[7] else None
            result["altitude_m"] = _float(fields[9])
        else:
            result["parse_errors"].append("unsupported_sentence_type")
    except (TypeError, ValueError, IndexError) as exc:
        result["parse_errors"].append(str(exc) or "malformed_nmea_record")
        result["fix_status"] = "invalid"

    logger_dt = _dt(record.get("logger_timestamp"))
    if result["gps_utc_date"] and result["gps_utc_time"]:
        try:
            hour, minute, second, microsecond = _nmea_time(result["gps_utc_time"])
            date = datetime.strptime(result["gps_utc_date"], "%Y-%m-%d")
            result["gps_utc_timestamp"] = (date + timedelta(hours=hour, minutes=minute, seconds=second, microseconds=microsecond)).isoformat(sep=" ", timespec="microseconds").rstrip("0").rstrip(".")
        except (TypeError, ValueError):
            result["parse_errors"].append("malformed_gps_datetime")
    elif result["gps_utc_time"] and (date_hint or logger_dt):
        try:
            base_date = date_hint or logger_dt.strftime("%Y-%m-%d")
            candidate = _nmea_datetime(base_date, result["gps_utc_time"])
            if previous_gps_timestamp is not None and date_hint:
                # Pick the nearest date around the RMC-derived date.  This
                # resolves GGA records that cross midnight without trusting a
                # logger clock that may itself be offset.
                candidates = [candidate + timedelta(days=delta) for delta in (-1, 0, 1)]
                candidate = min(candidates, key=lambda value: abs((value - previous_gps_timestamp).total_seconds()))
            result["gps_utc_timestamp"] = candidate.isoformat(sep=" ", timespec="microseconds").rstrip("0").rstrip(".")
            result["gps_date_source"] = "rmc_date_hint" if date_hint else "logger_date_fallback"
        except (TypeError, ValueError):
            result["parse_errors"].append("malformed_gps_time")
    if result["fix_status"] == "valid" and (result["latitude"] is None or result["longitude"] is None):
        result["parse_errors"].append("invalid_coordinates")
        result["fix_status"] = "invalid"
    return result


def parse_nmea_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parse an ordered GPS stream, carrying reliable RMC dates into GGA."""
    parsed = []
    date_hint = None
    previous_gps_timestamp = None
    for record in records:
        item = parse_nmea_record(record, date_hint=date_hint, previous_gps_timestamp=previous_gps_timestamp)
        parsed.append(item)
        reliable_rmc_date = item.get("sentence_type", "").endswith("RMC") and item.get("fix_status") == "valid" and item.get("checksum_valid") is not False and not [error for error in item.get("parse_errors", []) if error != "checksum_mismatch"]
        if reliable_rmc_date and item.get("gps_utc_date"):
            date_hint = item["gps_utc_date"]
        timestamp = _dt(item.get("gps_utc_timestamp"))
        if timestamp and item.get("fix_status") == "valid" and item.get("checksum_valid") is not False and not item.get("parse_errors"):
            previous_gps_timestamp = timestamp
    return parsed


def _haversine_meters(latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float) -> float:
    radius = 6_371_000.0
    lat_a, lat_b = math.radians(latitude_a), math.radians(latitude_b)
    delta_lat = math.radians(latitude_b - latitude_a)
    delta_lon = math.radians(longitude_b - longitude_a)
    value = math.sin(delta_lat / 2) ** 2 + math.cos(lat_a) * math.cos(lat_b) * math.sin(delta_lon / 2) ** 2
    return radius * 2 * math.atan2(math.sqrt(value), math.sqrt(max(0.0, 1 - value)))


def _anomaly(station_id: str, kind: str, rule_id: str, *, start: datetime | None = None, end: datetime | None = None, lines: list[Any] | None = None, weather_rows: list[Any] | None = None, observed_offset_seconds: float | None = None, severity: str = "warning", confidence: float = 0.5, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "station_id": station_id,
        "channel": "gps_location" if "LOCATION" in kind or "FIX" in kind else "logger_clock" if "CLOCK" in kind else "gps",
        "start_utc": _fmt(start),
        "end_utc": _fmt(end),
        "anomaly_type": kind,
        "original_value": None,
        "affected_records": list(weather_rows or []),
        "affected_row_references": list(weather_rows or []),
        "gps_source_line_references": list(lines or []),
        "observed_offset_seconds": observed_offset_seconds,
        "affected_observations": len(weather_rows or []),
        "duration_minutes": (end - start).total_seconds() / 60 if start and end else 0,
        "rule_id": rule_id,
        "severity": severity,
        "confidence": round(max(0.0, min(1.0, confidence)), 3),
        "evidence": evidence or {},
        "action": "PENDING",
        "decision_status": "pending",
    }


def _weather_rows_between(station: dict[str, Any], start: datetime | None, end: datetime | None, tolerance_minutes: float) -> list[int]:
    if not start or not end:
        return []
    rows = []
    tolerance = timedelta(minutes=tolerance_minutes)
    for record in station.get("records", []):
        timestamp = _dt((record.get("values") or {}).get("timestamp_utc"))
        if timestamp and start - tolerance <= timestamp <= end + tolerance:
            rows.append(record.get("source_row_number"))
    return rows


def _config(rules: dict[str, Any]) -> dict[str, Any]:
    result = dict(DEFAULTS)
    result.update(rules.get("gps", {}))
    return result


def validate_gps_station(station: dict[str, Any], rules: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate one normalized station's GPS records and clock evidence."""
    config = _config(rules or {})
    station_id = station.get("station_id")
    parsed = parse_nmea_records((station.get("gps_records") or {}).get("records", []))
    anomalies: list[dict[str, Any]] = []
    valid = []
    fix_failures = []
    for item in parsed:
        logger_dt = _dt(item.get("logger_timestamp"))
        parse_errors = [error for error in item["parse_errors"] if error != "checksum_mismatch"]
        if parse_errors:
            anomalies.append(_anomaly(station_id, "GPS_MALFORMED_RECORD", "GPS-PARSE", start=logger_dt, end=logger_dt, lines=[item.get("source_line_number")], severity="error", confidence=0.95, evidence={"parse_errors": parse_errors, "raw_line": item.get("raw_line"), "checksum_valid": item.get("checksum_valid")}))
        if "invalid_coordinates" in item["parse_errors"]:
            anomalies.append(_anomaly(station_id, "GPS_COORDINATE_INVALID", "GPS-COORDINATES", start=logger_dt, end=logger_dt, lines=[item.get("source_line_number")], severity="error", confidence=0.99, evidence={"latitude": item.get("latitude"), "longitude": item.get("longitude")}))
        if item["checksum_valid"] is False:
            anomalies.append(_anomaly(station_id, "GPS_CHECKSUM_FAILURE", "GPS-CHECKSUM", start=logger_dt, end=logger_dt, lines=[item.get("source_line_number")], severity="error", confidence=0.99, evidence={"raw_line": item.get("raw_line")}))
        if item["fix_status"] != "valid":
            fix_failures.append(item)
            continue
        # A checksum failure means the sentence is not reliable evidence for
        # location or clock alignment, even if its fields happen to parse.
        if item["checksum_valid"] is False or item["parse_errors"]:
            continue
        if not (-90 <= item["latitude"] <= 90 and -180 <= item["longitude"] <= 180):
            anomalies.append(_anomaly(station_id, "GPS_COORDINATE_INVALID", "GPS-COORDINATES", start=logger_dt, end=logger_dt, lines=[item.get("source_line_number")], severity="error", confidence=0.99, evidence={"latitude": item.get("latitude"), "longitude": item.get("longitude")}))
            continue
        if item.get("gps_utc_timestamp"):
            valid.append(item)

    if fix_failures:
        runs = []
        current = []
        for item in fix_failures:
            if current and item.get("source_line_number", 0) - current[-1].get("source_line_number", 0) > 3:
                runs.append(current)
                current = []
            current.append(item)
        if current:
            runs.append(current)
        for run in runs:
            start = _dt(run[0].get("logger_timestamp"))
            end = _dt(run[-1].get("logger_timestamp"))
            persistent = len(run) >= int(config["persistent_clock_min_fixes"]) and (not start or not end or (end - start).total_seconds() / 60 >= float(config["persistent_clock_min_duration_minutes"]))
            rows = _weather_rows_between(station, start, end, float(config["weather_association_tolerance_minutes"]))
            anomalies.append(_anomaly(station_id, "GPS_FIX_FAILURE", "GPS-FIX-QUALITY", start=start, end=end, lines=[item.get("source_line_number") for item in run], weather_rows=rows, severity="error" if persistent else "warning", confidence=0.9 if persistent else 0.7, evidence={"fix_statuses": [item.get("fix_status") for item in run], "fix_qualities": [item.get("fix_quality") for item in run], "persistent": persistent, "classification": "persistent" if persistent else "temporary"}))

    metadata = _metadata(station)
    station_lat, station_lon = _float(metadata.get("lat")), _float(metadata.get("lon"))
    location_entries = []
    if station_lat is not None and station_lon is not None:
        for item in valid:
            distance = _haversine_meters(station_lat, station_lon, item["latitude"], item["longitude"])
            if distance > float(config["location_tolerance_m"]):
                location_entries.append((item, distance))
        if location_entries:
            # GPS fixes are commonly hourly while weather observations are
            # sub-hourly.  Group by consecutive reliable GPS fixes rather
            # than using the weather association tolerance as a GPS cadence.
            runs = []
            current = []
            for item, distance in location_entries:
                if current and item.get("source_line_number", 0) - current[-1][0].get("source_line_number", 0) > 3:
                    runs.append(current)
                    current = []
                current.append((item, distance))
            if current:
                runs.append(current)
            for run in runs:
                start = _dt(run[0][0].get("logger_timestamp"))
                end = _dt(run[-1][0].get("logger_timestamp"))
                persistent = len(run) >= int(config["persistent_location_min_fixes"]) and (not start or not end or (end - start).total_seconds() / 60 >= float(config["persistent_location_min_duration_minutes"]))
                rows = _weather_rows_between(station, start, end, float(config["weather_association_tolerance_minutes"]))
                anomalies.append(_anomaly(station_id, "GPS_LOCATION_INCONSISTENCY" if persistent else "GPS_LOCATION_TRANSIENT", "GPS-LOCATION", start=start, end=end, lines=[item["source_line_number"] for item, _ in run], weather_rows=rows, severity="error" if persistent else "warning", confidence=0.95 if persistent else 0.7, evidence={"registered_latitude": station_lat, "registered_longitude": station_lon, "distances_m": [distance for _, distance in run], "tolerance_m": config["location_tolerance_m"], "persistent": persistent}))

    offsets = []
    for item in valid:
        logger_dt = _dt(item.get("logger_timestamp"))
        gps_dt = _dt(item.get("gps_utc_timestamp"))
        if logger_dt and gps_dt:
            offsets.append((item, (logger_dt - gps_dt).total_seconds()))
    offset_runs = []
    for item, offset in offsets:
        if not offset_runs or abs(offset - offset_runs[-1]["median_offset"]) > float(config["clock_offset_tolerance_seconds"]):
            offset_runs.append({"items": [(item, offset)], "median_offset": offset})
        else:
            offset_runs[-1]["items"].append((item, offset))
            offset_runs[-1]["median_offset"] = sorted(value for _, value in offset_runs[-1]["items"])[len(offset_runs[-1]["items"]) // 2]
    alignment = []
    for run in offset_runs:
        items = run["items"]
        # A one- or two-second transport/logging delay is within normal GPS
        # timing tolerance and is not a clock anomaly or correction proposal.
        if abs(run["median_offset"]) <= float(config["clock_offset_tolerance_seconds"]):
            continue
        start = _dt(items[0][0].get("logger_timestamp"))
        end = _dt(items[-1][0].get("logger_timestamp"))
        persistent = len(items) >= int(config["persistent_clock_min_fixes"]) and (not start or not end or (end - start).total_seconds() / 60 >= float(config["persistent_clock_min_duration_minutes"]))
        rows = _weather_rows_between(station, start, end, float(config["weather_association_tolerance_minutes"]))
        if persistent:
            anomalies.append(_anomaly(station_id, "GPS_CLOCK_OFFSET", "GPS-CLOCK-OFFSET", start=start, end=end, lines=[item["source_line_number"] for item, _ in items], weather_rows=rows, observed_offset_seconds=run["median_offset"], severity="error" if abs(run["median_offset"]) > 60 else "warning", confidence=min(0.99, 0.7 + len(items) / 100), evidence={"offsets_seconds": [value for _, value in items], "median_offset_seconds": run["median_offset"], "tolerance_seconds": config["clock_offset_tolerance_seconds"], "persistent": True, "classification": "persistent"}))
            for record in station.get("records", []):
                weather_dt = _dt((record.get("values") or {}).get("timestamp_utc"))
                if weather_dt and start <= weather_dt <= end:
                    proposed = weather_dt - timedelta(seconds=run["median_offset"])
                    alignment.append({"source_row_number": record.get("source_row_number"), "original_timestamp_utc": (record.get("values") or {}).get("timestamp_utc"), "proposed_timestamp_utc": _fmt(proposed), "offset_seconds": run["median_offset"], "status": "proposed_not_applied", "supporting_gps_source_lines": [item["source_line_number"] for item, _ in items]})
        else:
            anomalies.append(_anomaly(station_id, "GPS_CLOCK_OFFSET_TRANSIENT", "GPS-CLOCK-OFFSET", start=start, end=end, lines=[item["source_line_number"] for item, _ in items], weather_rows=rows, observed_offset_seconds=run["median_offset"], severity="warning", confidence=0.65, evidence={"offsets_seconds": [value for _, value in items], "median_offset_seconds": run["median_offset"], "tolerance_seconds": config["clock_offset_tolerance_seconds"], "persistent": False, "classification": "temporary"}))

    return {"parsed_records": parsed, "reliable_fixes": valid, "anomalies": anomalies, "proposed_timestamp_alignment": alignment, "alignment_status": "proposed_not_applied" if alignment else "no_supported_alignment"}


# Short alias for callers that use the same station-validator convention as
# validator.py and physical_validator.py.
validate_station = validate_gps_station

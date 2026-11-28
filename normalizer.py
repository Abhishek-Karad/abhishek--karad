"""Timestamp and numeric normalization for station weather records.

Normalization is deliberately non-destructive: every normalized record keeps
its original values and source row reference.  Invalid values become ``None``
in the normalized view and are described in ``normalization_issues``.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Iterable


WEATHER_NUMERIC_COLUMNS = (
    "temp_c",
    "rh_pct",
    "pressure_hpa",
    "wind_kmh",
    "wind_dir_deg",
    "rain_mm",
    "ghi_wm2",
)
TIMESTAMP_COLUMN = "timestamp_utc"
EXPECTED_UNITS = {
    "temp_c": "°C",
    "rh_pct": "%",
    "pressure_hpa": "hPa",
    "wind_kmh": "km/h",
    "wind_dir_deg": "degrees",
    "rain_mm": "mm",
    "ghi_wm2": "W/m²",
}
MISSING_TOKENS = {"", "null", "none", "na", "n/a", "missing"}


def _metadata_values(station: dict[str, Any]) -> dict[str, Any]:
    metadata = station.get("metadata") or {}
    return metadata.get("values", metadata)


def _parse_timestamp(value: Any) -> tuple[str | None, str | None, datetime | None]:
    if value is None:
        return None, "missing_timestamp", None
    original = str(value)
    stripped = original.strip()
    if stripped.lower() in MISSING_TOKENS:
        return None, "missing_timestamp", None
    # The pack documents logger timestamps without timezone offsets.  A value
    # with an offset is not silently converted because that would invent a
    # timezone assumption.  Explicit UTC (Z) is safe to normalize.
    candidates = [stripped]
    if stripped.endswith("Z"):
        candidates = [stripped[:-1]]
    if "+" in stripped or ("T" in stripped and stripped.rfind("-") > stripped.find("T")):
        return None, "timezone_offset_unsupported", None
    for candidate in candidates:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
            try:
                parsed = datetime.strptime(candidate, fmt)
                if parsed.microsecond:
                    normalized = parsed.isoformat(sep=" ", timespec="microseconds").rstrip("0").rstrip(".")
                elif "%S" in fmt:
                    normalized = parsed.isoformat(sep=" ", timespec="seconds")
                else:
                    normalized = parsed.isoformat(sep=" ", timespec="minutes")
                return normalized, None, parsed
            except ValueError:
                continue
    return None, "malformed_timestamp", None


def _parse_number(value: Any) -> tuple[float | int | None, str | None]:
    if value is None:
        return None, "missing_value"
    original = str(value)
    stripped = original.strip()
    if stripped.lower() in MISSING_TOKENS:
        return None, "missing_value"
    try:
        numeric = float(stripped)
    except (TypeError, ValueError):
        return None, "invalid_numeric"
    if not math.isfinite(numeric):
        return None, "invalid_numeric"
    return (int(numeric) if numeric.is_integer() else numeric), None


def normalize_station(station: dict[str, Any], expected_numeric_columns: Iterable[str] = WEATHER_NUMERIC_COLUMNS) -> dict[str, Any]:
    """Return a normalized station structure without modifying ``station``."""
    numeric_columns = tuple(expected_numeric_columns)
    raw_dataset = station.get("raw_weather_dataset") or {}
    normalized_records: list[dict[str, Any]] = []
    issue_count = 0
    issue_counts = {"missing_values": 0, "malformed_timestamps": 0, "invalid_numeric_values": 0, "timestamp_interval_mismatches": 0}
    station_normalization_issues: list[dict[str, Any]] = []
    previous_timestamp: datetime | None = None
    try:
        logging_interval_minutes = float(_metadata_values(station).get("logger_interval_min"))
    except (TypeError, ValueError):
        logging_interval_minutes = None

    for raw_record in raw_dataset.get("records", []):
        original_values = dict(raw_record.get("values") or {})
        values: dict[str, Any] = dict(original_values)
        record_issues: list[dict[str, Any]] = []

        normalized_timestamp, timestamp_issue, parsed_timestamp = _parse_timestamp(original_values.get(TIMESTAMP_COLUMN))
        values[TIMESTAMP_COLUMN] = normalized_timestamp
        if timestamp_issue:
            issue_count += 1
            issue_counts["malformed_timestamps" if timestamp_issue != "missing_timestamp" else "missing_values"] += 1
            timestamp_issue_record = {"column": TIMESTAMP_COLUMN, "kind": timestamp_issue, "original_value": original_values.get(TIMESTAMP_COLUMN), "source_row_number": raw_record.get("source_row_number")}
            record_issues.append(timestamp_issue_record)
            station_normalization_issues.append(timestamp_issue_record)
            # An invalid timestamp breaks interval comparison until the next
            # valid timestamp establishes a new reference point.
            previous_timestamp = None
        values["timestamp_precision"] = "microseconds" if parsed_timestamp and parsed_timestamp.microsecond else "seconds" if parsed_timestamp and original_values.get(TIMESTAMP_COLUMN) and str(original_values.get(TIMESTAMP_COLUMN)).strip().count(":") >= 2 else "minutes"
        values["timestamp_utc_minute"] = parsed_timestamp.strftime("%Y-%m-%d %H:%M") if parsed_timestamp else None

        if parsed_timestamp and previous_timestamp and logging_interval_minutes:
            actual_interval_minutes = (parsed_timestamp - previous_timestamp).total_seconds() / 60
            if actual_interval_minutes != logging_interval_minutes:
                interval_issue = {
                    "column": TIMESTAMP_COLUMN,
                    "kind": "timestamp_interval_mismatch",
                    "source_row_number": raw_record.get("source_row_number"),
                    "previous_timestamp": previous_timestamp.isoformat(sep=" "),
                    "current_timestamp": normalized_timestamp,
                    "expected_interval_minutes": logging_interval_minutes,
                    "actual_interval_minutes": actual_interval_minutes,
                }
                record_issues.append(interval_issue)
                station_normalization_issues.append(interval_issue)
                issue_counts["timestamp_interval_mismatches"] += 1
        if parsed_timestamp:
            previous_timestamp = parsed_timestamp

        for column in numeric_columns:
            normalized, numeric_issue = _parse_number(original_values.get(column))
            values[column] = normalized
            if numeric_issue:
                issue_count += 1
                issue_counts["missing_values" if numeric_issue == "missing_value" else "invalid_numeric_values"] += 1
                numeric_issue_record = {"column": column, "kind": numeric_issue, "original_value": original_values.get(column), "source_row_number": raw_record.get("source_row_number")}
                record_issues.append(numeric_issue_record)
                station_normalization_issues.append(numeric_issue_record)

        normalized_records.append({
            "source_row_number": raw_record.get("source_row_number"),
            "record_order": raw_record.get("record_order"),
            "original_values": original_values,
            "values": values,
            "normalization_issues": record_issues,
        })

    return {
        "station_id": station.get("station_id"),
        "metadata": station.get("metadata"),
        "gps_records": station.get("gps_records", {"records": []}),
        "maintenance_information": station.get("maintenance_information", []),
        "loader_issues": list(station.get("issues", [])),
        "issues": list(station.get("issues", [])),
        "source_file": raw_dataset.get("source_file"),
        "columns": list(raw_dataset.get("columns") or []),
        "records": normalized_records,
        "normalization_summary": {
            "rows_read": len(normalized_records),
            "invalid_cells": issue_count,
            "missing_values": issue_counts["missing_values"],
            "malformed_timestamps": issue_counts["malformed_timestamps"],
            "invalid_numeric_values": issue_counts["invalid_numeric_values"],
            "timestamp_interval_mismatches": issue_counts["timestamp_interval_mismatches"],
            "normalization_issues": station_normalization_issues,
            "timestamp_format": "YYYY-MM-DD HH:MM",
            "missing_value_representation": None,
        },
        "unit_validation": {
            "expected_units": EXPECTED_UNITS,
            "documented_units": EXPECTED_UNITS,
            "source_units": None,
            "conversion_applied": False,
            "unit_conversions": [],
            "status": "documented_units_preserved_no_conversion",
            "note": "Units are carried from the data-pack documentation; source-unit conversion is not inferred or applied.",
        },
    }


def normalize_loaded_pack(loaded: dict[str, Any]) -> dict[str, Any]:
    """Normalize every station in a loader manifest-shaped object."""
    return {
        "loader_manifest": loaded.get("manifest"),
        "stations": [normalize_station(station) for station in loaded.get("stations", [])],
    }

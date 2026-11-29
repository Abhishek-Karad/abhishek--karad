"""Non-destructive structural validation for normalized weather data."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
from typing import Any

from .normalizer import WEATHER_NUMERIC_COLUMNS


EXPECTED_WEATHER_COLUMNS = {"timestamp_utc", *WEATHER_NUMERIC_COLUMNS}
TIMESTAMP_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f")


def _parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    for fmt in TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(str(value), fmt)
        except (TypeError, ValueError):
            pass
    return None


def _format_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.microsecond:
        return value.isoformat(sep=" ", timespec="microseconds").rstrip("0").rstrip(".")
    if value.second:
        return value.isoformat(sep=" ", timespec="seconds")
    return value.isoformat(sep=" ", timespec="minutes")


def _metadata_values(station: dict[str, Any]) -> dict[str, Any]:
    metadata = station.get("metadata") or {}
    return metadata.get("values", metadata)


def _anomaly(station_id: str | None, anomaly_type: str, rule_id: str, *, channel: str | None = None, start: str | None = None, end: str | None = None, original_value: Any = None, rows: list[Any] | None = None, count: int = 1, duration_minutes: float = 0, severity: str = "warning", evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    affected = list(rows or [])
    return {
        "station_id": station_id, "channel": channel, "start_utc": start, "end_utc": end,
        "anomaly_type": anomaly_type, "original_value": original_value,
        "affected_records": affected, "affected_row_references": affected,
        "affected_observations": count, "duration_minutes": duration_minutes,
        "rule_id": rule_id, "severity": severity, "evidence": evidence or {},
        "action": "PENDING", "decision_status": "pending",
    }


def load_validation_rules(path: str | Path) -> dict[str, Any]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not load validation rules {path}: {exc}") from exc


def validate_schema(station: dict[str, Any], anomalies: list[dict[str, Any]]) -> dict[str, Any]:
    columns = list(station.get("columns", []))
    seen: set[str] = set()
    duplicate_columns = []
    for column in columns:
        if column in seen:
            duplicate_columns.append(column)
        seen.add(column)
    missing = sorted(EXPECTED_WEATHER_COLUMNS - set(columns))
    unexpected = sorted(set(columns) - EXPECTED_WEATHER_COLUMNS)
    if missing or unexpected or duplicate_columns:
        anomalies.append(_anomaly(station.get("station_id"), "SCHEMA_INCONSISTENCY", "STRUCT-SCHEMA", severity="error", evidence={"missing_columns": missing, "unexpected_columns": unexpected, "duplicate_columns": duplicate_columns}))
    return {"missing_columns": missing, "unexpected_columns": unexpected, "duplicate_columns": duplicate_columns}


def validate_metadata(station: dict[str, Any], anomalies: list[dict[str, Any]]) -> dict[str, Any]:
    station_id = station.get("station_id")
    metadata = station.get("metadata")
    values = _metadata_values(station)
    errors: list[str] = []
    if not metadata:
        errors.append("missing_metadata")
    if str(values.get("station_id", station_id)).strip() != str(station_id):
        errors.append("station_id_mismatch")
    bounds = {"lat": (-90, 90), "lon": (-180, 180)}
    for field in ("lat", "lon", "elevation_m", "logger_interval_min"):
        try:
            number = float(values.get(field))
            if not math.isfinite(number):
                raise ValueError("non_finite")
            if field in bounds and not bounds[field][0] <= number <= bounds[field][1]:
                errors.append(f"{field}_out_of_range")
            if field == "logger_interval_min" and number <= 0:
                errors.append("invalid_logging_interval")
        except (TypeError, ValueError):
            errors.append(f"malformed_{field}")
    if any(issue.get("code") == "schema_inconsistency" and "Duplicate station_id" in issue.get("message", "") for issue in station.get("loader_issues", station.get("issues", []))):
        errors.append("duplicate_metadata_station_id")
    if errors:
        anomalies.append(_anomaly(station_id, "METADATA_INVALID", "STRUCT-METADATA", severity="error", evidence={"errors": errors}))
    return {"valid": not errors, "errors": errors}


def _normalization_anomalies(station: dict[str, Any]) -> list[dict[str, Any]]:
    issues = list((station.get("normalization_summary") or {}).get("normalization_issues", []))
    if not issues:
        for record in station.get("records", []):
            issues.extend({**item, "source_row_number": record.get("source_row_number")} for item in record.get("normalization_issues", []))
    result = []
    for item in issues:
        kind = item.get("kind", "normalization_error")
        result.append(_anomaly(station.get("station_id"), "NORMALIZATION_ISSUE", f"STRUCT-NORMALIZATION-{kind.upper()}", channel=item.get("column"), original_value=item.get("original_value"), rows=[item.get("source_row_number")] if item.get("source_row_number") is not None else [], severity="warning" if kind == "missing_value" else "error", evidence={key: value for key, value in item.items() if key not in {"column", "original_value", "source_row_number"}}))
    return result


def _duplicate_runs(station: dict[str, Any]) -> list[tuple[str, list[dict[str, Any]]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in station.get("records", []):
        timestamp = (record.get("values") or {}).get("timestamp_utc")
        if timestamp:
            grouped[str(timestamp)].append(record)
    return [(timestamp, records) for timestamp, records in grouped.items() if len(records) > 1]


def validate_duplicates(station: dict[str, Any], anomalies: list[dict[str, Any]]) -> dict[str, Any]:
    groups = _duplicate_runs(station)
    duplicate_rows = 0
    extra_rows = 0
    identical_groups = 0
    conflicting_groups = 0
    evidence_groups = []
    for timestamp, records in groups:
        snapshots = [{column: (record.get("values") or {}).get(column) for column in WEATHER_NUMERIC_COLUMNS} for record in records]
        conflicts = sorted({column for column in WEATHER_NUMERIC_COLUMNS if len({snapshot[column] for snapshot in snapshots}) > 1})
        identical = not conflicts and all(snapshot == snapshots[0] for snapshot in snapshots[1:])
        anomaly_type = "DUPLICATE_IDENTICAL" if identical else "DUPLICATE_CONFLICTING"
        if identical:
            identical_groups += 1
        else:
            conflicting_groups += 1
        duplicate_rows += len(records)
        extra_rows += len(records) - 1
        row_refs = [record.get("source_row_number") for record in records]
        record_evidence = [{"source_row_number": record.get("source_row_number"), "original_values": record.get("original_values", {}), "normalized_values": record.get("values", {})} for record in records]
        consecutive = all(records[index + 1].get("record_order", 0) == records[index].get("record_order", 0) + 1 for index in range(len(records) - 1))
        evidence_groups.append({"timestamp": timestamp, "type": anomaly_type, "rows": row_refs, "consecutive": consecutive})
        anomalies.append(_anomaly(station.get("station_id"), anomaly_type, "STRUCT-DUPLICATE-IDENTICAL" if identical else "STRUCT-DUPLICATE-CONFLICT", start=timestamp, end=timestamp, rows=row_refs, count=len(records), severity="warning" if identical else "error", evidence={"duplicate_count": len(records), "extra_duplicate_rows": len(records) - 1, "conflicting_channels": conflicts, "consecutive": consecutive, "duplicate_kind": "consecutive" if consecutive else "historical_non_consecutive", "records": record_evidence}))
    return {"duplicate_timestamp_groups": len(groups), "duplicate_timestamps": len({timestamp for timestamp, _ in groups}), "duplicate_rows_in_groups": duplicate_rows, "extra_duplicate_rows": extra_rows, "identical_duplicate_groups": identical_groups, "conflicting_duplicate_groups": conflicting_groups, "groups": evidence_groups}


def validate_chronology(station: dict[str, Any], anomalies: list[dict[str, Any]], interval_minutes: float | None, grid_anchor: datetime | None = None) -> dict[str, Any]:
    previous = None
    seen_timestamps: set[str] = set()
    backward = irregular = grid_mismatches = 0
    transitions = []
    for record in station.get("records", []):
        values = record.get("values") or {}
        timestamp_text = values.get("timestamp_utc")
        current = _parse_datetime(timestamp_text)
        if current is None:
            continue
        if interval_minutes:
            anchor = grid_anchor or datetime(current.year, current.month, current.day)
            offset_seconds = (current - anchor).total_seconds()
            if current.microsecond or offset_seconds % (interval_minutes * 60) != 0:
                grid_mismatches += 1
                anomalies.append(_anomaly(station.get("station_id"), "TIMESTAMP_GRID_MISMATCH", "STRUCT-TIMESTAMP-GRID", channel="timestamp_utc", start=str(timestamp_text), end=str(timestamp_text), rows=[record.get("source_row_number")], evidence={"logging_interval_minutes": interval_minutes, "timestamp_precision": values.get("timestamp_precision")}))
        if previous is not None:
            delta_seconds = (current - previous[0]).total_seconds()
            if delta_seconds < 0:
                backward += 1
                historical_duplicate = str(timestamp_text) in seen_timestamps
                transitions.append({"from": _format_datetime(previous[0]), "to": _format_datetime(current), "delta_seconds": delta_seconds, "from_row": previous[1].get("source_row_number"), "to_row": record.get("source_row_number"), "historical_duplicate": historical_duplicate})
                anomalies.append(_anomaly(station.get("station_id"), "BACKWARD_TIMESTAMP", "STRUCT-CHRONOLOGY-BACKWARD", channel="timestamp_utc", start=str(timestamp_text), end=_format_datetime(previous[0]), rows=[previous[1].get("source_row_number"), record.get("source_row_number")], count=2, evidence={"delta_seconds": delta_seconds, "possible_clock_shift": not historical_duplicate, "historical_duplicate": historical_duplicate}))
            elif interval_minutes and delta_seconds != interval_minutes * 60:
                irregular += 1
                anomalies.append(_anomaly(station.get("station_id"), "IRREGULAR_LOGGING_INTERVAL", "STRUCT-CHRONOLOGY-INTERVAL", channel="timestamp_utc", start=_format_datetime(previous[0]), end=_format_datetime(current), rows=[previous[1].get("source_row_number"), record.get("source_row_number")], count=2, evidence={"actual_interval_minutes": delta_seconds / 60, "expected_interval_minutes": interval_minutes}))
        seen_timestamps.add(str(timestamp_text))
        previous = (current, record)
    return {"backward_timestamps": backward, "irregular_intervals": irregular, "timestamp_grid_mismatches": grid_mismatches, "transitions": transitions}


def _coverage_period(rules: dict[str, Any], valid_timestamps: list[datetime]) -> tuple[datetime | None, datetime | None, str]:
    configured = rules.get("reporting_period") or {}
    start = _parse_datetime(configured.get("start_utc"))
    end = _parse_datetime(configured.get("end_utc"))
    if start and end:
        return start, end, "configured"
    if valid_timestamps:
        return min(valid_timestamps), max(valid_timestamps), "observed_range_assumed"
    return None, None, "unavailable"


def _missing_event(station_id: str, missing: list[datetime], interval_minutes: float, left: datetime | None, right: datetime | None, kind: str, provisional: bool) -> dict[str, Any]:
    observed_gap = (right - left).total_seconds() / 60 if left and right else None
    duration = len(missing) * interval_minutes
    return _anomaly(station_id, "MISSING_INTERVAL", "STRUCT-MISSING-INTERVAL", channel="timestamp_utc", start=_format_datetime(missing[0]), end=_format_datetime(missing[-1]), rows=[], count=0, duration_minutes=duration, evidence={"start_utc": _format_datetime(missing[0]), "end_utc": _format_datetime(missing[-1]), "missing_observations": len(missing), "missing_duration_minutes": duration, "observed_gap_duration_minutes": observed_gap, "boundary_type": kind, "provisional_clock_error": provisional, "missing_timestamps": [_format_datetime(value) for value in missing]})


def validate_missing_intervals(station: dict[str, Any], anomalies: list[dict[str, Any]], interval_minutes: float | None, rules: dict[str, Any], clock_error: bool) -> dict[str, Any]:
    valid_times = [timestamp for record in station.get("records", []) if (timestamp := _parse_datetime((record.get("values") or {}).get("timestamp_utc"))) is not None]
    if not interval_minutes or not valid_times:
        return {"missing_observations": 0, "missing_interval_events": 0, "coverage_basis": "unavailable", "events": []}
    coverage_start, coverage_end, coverage_basis = _coverage_period(rules, valid_times)
    if coverage_start is None or coverage_end is None or coverage_end < coverage_start:
        return {"missing_observations": 0, "missing_interval_events": 0, "coverage_basis": "unavailable", "events": []}
    observed = set(valid_times)
    expected = []
    current = coverage_start
    step = timedelta(minutes=interval_minutes)
    while current <= coverage_end:
        expected.append(current)
        current += step
    missing = [timestamp for timestamp in expected if timestamp not in observed]
    events = []
    if missing:
        run = [missing[0]]
        for timestamp in missing[1:] + [None]:
            if timestamp is not None and timestamp - run[-1] == step:
                run.append(timestamp)
                continue
            left = run[0] - step if run[0] > coverage_start else None
            right = run[-1] + step if run[-1] < coverage_end else None
            kind = "internal" if left and right else "leading" if right else "trailing"
            event = _missing_event(station.get("station_id"), run, interval_minutes, left, right, kind, clock_error)
            anomalies.append(event)
            events.append(event)
            if timestamp is not None:
                run = [timestamp]
    return {"missing_observations": len(missing), "missing_interval_events": len(events), "coverage_basis": coverage_basis, "events": events}


def validate_station(station: dict[str, Any], rules: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rules = rules or {}
    anomalies: list[dict[str, Any]] = []
    records = station.get("records", [])
    validate_schema(station, anomalies)
    metadata = validate_metadata(station, anomalies)
    normalization_anomalies = _normalization_anomalies(station)
    anomalies.extend(normalization_anomalies)
    duplicate_stats = validate_duplicates(station, anomalies)
    try:
        interval_minutes = float(_metadata_values(station).get("logger_interval_min"))
        if not math.isfinite(interval_minutes) or interval_minutes <= 0:
            interval_minutes = None
    except (TypeError, ValueError):
        interval_minutes = None
    configured_start = _parse_datetime((rules.get("reporting_period") or {}).get("start_utc"))
    first_valid = next((_parse_datetime((record.get("values") or {}).get("timestamp_utc")) for record in records if _parse_datetime((record.get("values") or {}).get("timestamp_utc")) is not None), None)
    chronology = validate_chronology(station, anomalies, interval_minutes, configured_start or first_valid)
    missing = validate_missing_intervals(station, anomalies, interval_minutes, rules, chronology["backward_timestamps"] > 0)
    valid_times = [timestamp for record in records if (timestamp := _parse_datetime((record.get("values") or {}).get("timestamp_utc"))) is not None]
    sorted_records = sorted((record for record in records if _parse_datetime((record.get("values") or {}).get("timestamp_utc")) is not None), key=lambda record: _parse_datetime((record.get("values") or {}).get("timestamp_utc")))
    summary = {
        "station_id": station.get("station_id"), "rows_read": len(records), "rows_written": len(records), "rows_dropped": 0,
        "invalid_cells": (station.get("normalization_summary") or {}).get("invalid_cells", 0),
        **{key: value for key, value in duplicate_stats.items() if key != "groups"},
        "missing_intervals": missing["missing_observations"], "missing_interval_events": missing["missing_interval_events"], "missing_interval_coverage_basis": missing["coverage_basis"], "gap_details": [event["evidence"] for event in missing["events"]],
        "backward_timestamps": chronology["backward_timestamps"], "non_chronological_transitions": chronology["backward_timestamps"], "irregular_intervals": chronology["irregular_intervals"], "timestamp_grid_mismatches": chronology["timestamp_grid_mismatches"],
        "normalization_issue_count": len(normalization_anomalies), "metadata_valid": metadata["valid"],
        "start_utc": _format_datetime(min(valid_times)) if valid_times else None, "end_utc": _format_datetime(max(valid_times)) if valid_times else None,
        "chronologically_sorted_records": sorted_records, "clock_error_transitions": chronology["transitions"],
    }
    return anomalies, summary


def validate_pack(normalized: dict[str, Any], rules: dict[str, Any] | None = None) -> dict[str, Any]:
    anomalies: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []
    stations: list[dict[str, Any]] = []
    for station in normalized.get("stations", []):
        station_anomalies, summary = validate_station(station, rules)
        anomalies.extend(station_anomalies)
        summary_without_records = {key: value for key, value in summary.items() if key != "chronologically_sorted_records"}
        summaries.append(summary_without_records)
        stations.append({**station, "chronologically_sorted_records": summary["chronologically_sorted_records"], "structural_anomalies": station_anomalies, "validation_summary": summary_without_records})
    return {"stations": stations, "anomalies": anomalies, "summaries": summaries}

"""Config-driven physical validation of normalized station observations.

This module only registers evidence.  It never removes or changes a reading.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from collections import defaultdict
import math
from typing import Any


TIMESTAMP_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f")
TEMPORAL_KEYS = ("spike_delta", "rolling_window", "mad_multiplier", "flatline_min_samples", "flatline_tolerance", "shift_threshold", "shift_window", "shift_min_samples", "shift_recovery_samples", "shift_min_total_samples")


def _number(value: Any, label: str, *, minimum: float | None = None, strictly_positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if strictly_positive and number <= 0:
        raise ValueError(f"{label} must be greater than zero")
    if minimum is not None and number < minimum:
        raise ValueError(f"{label} must be at least {minimum}")
    return number


def _metadata_number(value: Any, label: str, *, strictly_positive: bool = False) -> float:
    """Parse loader-preserved metadata values, which are commonly strings."""
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not math.isfinite(number) or (strictly_positive and number <= 0):
        raise ValueError(f"{label} must be a finite number{' greater than zero' if strictly_positive else ''}")
    return number


def validate_rules(rules: dict[str, Any]) -> None:
    """Validate channel mappings and every configured numeric threshold."""
    channels = rules.get("channels")
    if not isinstance(channels, dict) or not channels:
        raise ValueError("rules must contain a non-empty channels mapping")
    for channel, parameter in channels.items():
        if not isinstance(channel, str) or not isinstance(parameter, str):
            raise ValueError("channel mappings must contain string names")
        config = rules.get(parameter)
        if not isinstance(config, dict):
            raise ValueError(f"missing rules for channel {channel}: {parameter}")
        if parameter != "pressure" and "min" not in config:
            raise ValueError(f"missing minimum threshold for {parameter}")
        if "min" in config:
            _number(config["min"], f"{parameter}.min")
        if "max" in config:
            _number(config["max"], f"{parameter}.max")
        if "min" in config and "max" in config and float(config["min"]) > float(config["max"]):
            raise ValueError(f"{parameter}.min cannot exceed {parameter}.max")
        enabled = config.get("enabled", {})
        if not isinstance(enabled, dict):
            raise ValueError(f"{parameter}.enabled must be an object")
        for key in TEMPORAL_KEYS:
            if key in config:
                _number(config[key], f"{parameter}.{key}", minimum=0, strictly_positive=key in {"rolling_window", "flatline_min_samples", "shift_window", "shift_min_samples", "shift_recovery_samples", "shift_min_total_samples"})
        if parameter == "pressure":
            if config.get("elevation_aware") and config.get("pressure_type") not in {"station_level", "sea_level"}:
                raise ValueError("pressure.pressure_type must be station_level or sea_level")
            if config.get("elevation_aware"):
                _number(config.get("tolerance_hpa"), "pressure.tolerance_hpa", minimum=0)


def _metadata_values(station: dict[str, Any]) -> dict[str, Any]:
    metadata = station.get("metadata") or {}
    return metadata.get("values", metadata)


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


def _pressure_expected(elevation_m: float) -> float:
    """Estimate station-level pressure using the standard-atmosphere model."""
    return 1013.25 * (1 - 2.25577e-5 * elevation_m) ** 5.25588


def _record_evidence(record: dict[str, Any], channel: str, *, threshold: dict[str, Any], value: float) -> dict[str, Any]:
    return {
        "source_row_number": record.get("source_row_number"),
        "timestamp_utc": (record.get("values") or {}).get("timestamp_utc"),
        "observed_value": value,
        "original_value": (record.get("original_values") or {}).get(channel),
        "violated_threshold": threshold,
    }


def _event(station_id: str, channel: str, kind: str, parameter: str, records: list[dict[str, Any]], evidence: list[dict[str, Any]], severity: str) -> dict[str, Any]:
    start = _parse_datetime((records[0].get("values") or {}).get("timestamp_utc"))
    end = _parse_datetime((records[-1].get("values") or {}).get("timestamp_utc"))
    return {
        "station_id": station_id,
        "channel": channel,
        "start_utc": _format_datetime(start),
        "end_utc": _format_datetime(end),
        "anomaly_type": kind,
        "original_value": evidence[0].get("original_value"),
        "affected_records": [record.get("source_row_number") for record in records],
        "affected_row_references": [record.get("source_row_number") for record in records],
        "affected_observations": len(records),
        "duration_minutes": (end - start).total_seconds() / 60 if start and end else 0,
        "rule_id": f"PHYS-{parameter.upper()}-RANGE",
        "severity": severity,
        "evidence": {"observations": evidence, "observation_count": len(evidence)},
        "action": "PENDING",
        "decision_status": "pending",
    }


def _consolidate(station_id: str, channel: str, parameter: str, kind: str, entries: list[tuple[dict[str, Any], dict[str, Any]]], interval_minutes: float) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    current_records: list[dict[str, Any]] = []
    current_evidence: list[dict[str, Any]] = []
    previous_time: datetime | None = None
    severity = "warning" if kind == "SUSPICIOUS_RANGE" else "error"
    for record, evidence in entries:
        timestamp = _parse_datetime((record.get("values") or {}).get("timestamp_utc"))
        contiguous = previous_time is not None and timestamp is not None and (timestamp - previous_time).total_seconds() == interval_minutes * 60
        if current_records and not contiguous:
            events.append(_event(station_id, channel, kind, parameter, current_records, current_evidence, severity))
            current_records, current_evidence = [], []
        current_records.append(record)
        current_evidence.append(evidence)
        previous_time = timestamp
    if current_records:
        events.append(_event(station_id, channel, kind, parameter, current_records, current_evidence, severity))
    return events


def _pressure_limits(station: dict[str, Any], parameter_config: dict[str, Any]) -> tuple[tuple[float, float] | None, dict[str, Any]]:
    if not parameter_config.get("elevation_aware"):
        return None, {"status": "not_configured"}
    if parameter_config.get("pressure_type") != "station_level":
        return None, {"status": "skipped", "reason": "pressure_type_not_station_level"}
    values = _metadata_values(station)
    try:
        elevation = _metadata_number(values.get("elevation_m"), "metadata.elevation_m")
    except ValueError as exc:
        return None, {"status": "skipped", "reason": "missing_or_malformed_elevation", "detail": str(exc)}
    expected = _pressure_expected(elevation)
    tolerance = _number(parameter_config.get("tolerance_hpa"), "pressure.tolerance_hpa", minimum=0)
    return (expected - tolerance, expected + tolerance), {"status": "applied", "pressure_type": "station_level", "elevation_m": elevation, "expected_hpa": expected, "tolerance_hpa": tolerance, "source": parameter_config.get("pressure_type_source")}


def validate_station_physical(station: dict[str, Any], rules: dict[str, Any], structural_anomalies: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Validate all mapped channels for one station without mutating records."""
    validate_rules(rules)
    station_id = station.get("station_id")
    channel_map = rules["channels"]
    values_by_channel: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    invalid_cells: set[tuple[Any, str]] = set()
    suspicious_cells: set[tuple[Any, str]] = set()
    pressure_parameter = channel_map.get("pressure_hpa") or next((parameter for channel, parameter in channel_map.items() if parameter == "pressure"), None)
    pressure_limit, pressure_note = _pressure_limits(station, rules.get(pressure_parameter, {}) if pressure_parameter else {})
    try:
        interval_minutes = _metadata_number(_metadata_values(station).get("logger_interval_min"), "metadata.logger_interval_min", strictly_positive=True)
    except ValueError:
        interval_minutes = 0

    for channel, parameter in channel_map.items():
        config = rules[parameter]
        lower, upper = config.get("min"), config.get("max")
        if parameter == "pressure" and pressure_limit is not None:
            lower, upper = pressure_limit
        entries: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
        for record in station.get("records", []):
            value = (record.get("values") or {}).get(channel)
            if value is None or isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                continue
            violation = None
            if lower is not None and value < lower:
                violation = {"bound": "min", "threshold": lower, "threshold_source": "elevation_aware" if parameter == "pressure" and pressure_limit else "configured"}
            elif upper is not None and value > upper:
                violation = {"bound": "max", "threshold": upper, "threshold_source": "elevation_aware" if parameter == "pressure" and pressure_limit else "configured"}
            if not violation:
                continue
            # Temperature, irradiance, and elevation-aware pressure limits are
            # screening ranges; the other configured limits are operational.
            suspicious = parameter in {"temperature", "solar_irradiance", "pressure"}
            kind = "SUSPICIOUS_RANGE" if suspicious else "PHYSICAL_RANGE_VIOLATION"
            evidence = _record_evidence(record, channel, threshold={**violation, "parameter": parameter}, value=float(value))
            entries[kind].append((record, evidence))
            if suspicious:
                suspicious_cells.add((record.get("source_row_number"), channel))
            else:
                invalid_cells.add((record.get("source_row_number"), channel))
        for kind, entries_for_kind in entries.items():
            entries_for_kind.sort(key=lambda pair: (_parse_datetime((pair[0].get("values") or {}).get("timestamp_utc")) or datetime.max, pair[0].get("record_order") or 0))
            # If interval metadata is unavailable, do not merge events based on
            # an invented interval; retain one event per affected observation.
            if interval_minutes:
                values_by_channel.setdefault((channel, kind), []).extend(entries_for_kind)
            else:
                values_by_channel.setdefault((channel, kind), []).extend(entries_for_kind)

    anomalies: list[dict[str, Any]] = []
    for (channel, kind), entries in values_by_channel.items():
        parameter = channel_map[channel]
        anomalies.extend(_consolidate(station_id, channel, parameter, kind, entries, interval_minutes))

    # Metadata coordinates are owned by structural validation.  Do not emit
    # duplicate physical metadata anomalies here.
    structural_types = {item.get("anomaly_type") for item in (structural_anomalies or [])}
    if "METADATA_INVALID" not in structural_types:
        # No metadata anomaly is generated here; this branch documents the
        # ownership boundary and prevents duplicate registry entries.
        pass
    return {
        "anomalies": anomalies,
        "ineligible_cells": sorted(invalid_cells),
        "suspicious_cells": sorted(suspicious_cells),
        "pressure_validation": pressure_note,
        "threshold_validation": "passed",
    }

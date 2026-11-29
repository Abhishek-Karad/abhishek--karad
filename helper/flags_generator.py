"""Generate assignment-facing flags from the existing detection registry.

This module performs no new detection.  It consolidates existing anomaly
records, assigns only supported actions, and preserves unresolved decisions in
a separate review file.
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Any


FLAG_COLUMNS = ["station_id", "channel", "start_utc", "end_utc", "issue", "action", "note"]
VALID_ACTIONS = {"exclude", "correct", "keep"}
TIME_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f")


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    for fmt in TIME_FORMATS:
        try:
            return datetime.strptime(str(value), fmt)
        except (TypeError, ValueError):
            continue
    return None


def _minute(value: Any) -> str | None:
    parsed = _parse_time(value)
    return parsed.strftime("%Y-%m-%d %H:%M") if parsed else None


def _load_records(detection_file: str | Path) -> tuple[list[dict[str, Any]], Path]:
    path = Path(detection_file)
    if path.suffix.lower() == ".json" and path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("anomalies"), list):
            raise ValueError("detected anomaly JSON must contain an anomalies list")
        records = list(data["anomalies"])
        for index, record in enumerate(records, start=1):
            if not isinstance(record, dict):
                raise ValueError(f"anomaly record {index} is not an object")
            record.setdefault("_source_anomaly_id", record.get("anomaly_id") or f"input-{index:06d}")
            record["_input_index"] = index
        return records, path
    if path.suffix.lower() != ".json" and path.exists():
        fallback = path
    else:
        fallback = path.with_suffix(".csv")
    if not fallback.exists():
        raise FileNotFoundError(f"detection file not found: {path} or {fallback}")
    records = []
    with fallback.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"station_id", "anomaly_type", "start_utc", "end_utc"}
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            raise ValueError(f"anomaly CSV must contain {sorted(required)}")
        for row in reader:
            for field in ("affected_records", "gps_source_line_references"):
                try:
                    row[field] = json.loads(row.get(field) or "[]")
                except json.JSONDecodeError:
                    row[field] = []
            try:
                row["observed_offset_seconds"] = float(row["observed_offset_seconds"]) if row.get("observed_offset_seconds") else None
            except ValueError:
                row["observed_offset_seconds"] = None
            try:
                row["evidence"] = json.loads(row.get("evidence") or "{}")
            except json.JSONDecodeError:
                row["evidence"] = {"raw": row.get("evidence")}
            records.append(row)
    for index, record in enumerate(records, start=1):
        record.setdefault("_source_anomaly_id", record.get("anomaly_id") or f"input-{index:06d}")
        record["_input_index"] = index
    return records, fallback


def _metadata_map(station_metadata: Any) -> dict[str, dict[str, Any]]:
    if station_metadata is None:
        return {}
    if isinstance(station_metadata, dict):
        return station_metadata
    result = {}
    for item in station_metadata:
        if isinstance(item, dict) and item.get("station_id"):
            result[item["station_id"]] = item
    return result


def _interval_minutes(station_id: str, metadata: dict[str, dict[str, Any]]) -> float:
    item = metadata.get(station_id, {})
    values = item.get("values", item)
    try:
        value = float(values.get("logger_interval_min"))
        return value if value > 0 else 10.0
    except (AttributeError, TypeError, ValueError):
        return 10.0


def _actual_duration_minutes(item: dict[str, Any]) -> float | None:
    start = _parse_time(item.get("start_utc"))
    end = _parse_time(item.get("end_utc"))
    if not start or not end or end < start:
        return None
    return (end - start).total_seconds() / 60.0


def _is_gps(item: dict[str, Any]) -> bool:
    return str(item.get("anomaly_type", "")).startswith("GPS_")


def _channel(item: dict[str, Any]) -> str:
    anomaly_type = str(item.get("anomaly_type", ""))
    channel = item.get("channel")
    if _is_gps(item) and ("LOCATION" in anomaly_type or "FIX" in anomaly_type or "CHECKSUM" in anomaly_type):
        return "metadata"
    if _is_gps(item) and "CLOCK" in anomaly_type:
        return "timestamp_utc"
    if channel in {"timestamp_utc", "logger_clock"}:
        return "timestamp_utc"
    return channel or "all"


def _affected_rows(item: dict[str, Any]) -> set[int]:
    rows = set()
    for value in item.get("affected_records", []) or []:
        try:
            rows.add(int(value))
        except (TypeError, ValueError):
            continue
    return rows


def _alignment_is_verified(item: dict[str, Any], alignment_proposals: dict[str, list[dict[str, Any]]] | None) -> bool:
    """Accept only an explicitly verified, covered alignment proposal.

    The GPS validator currently emits ``proposed_not_applied`` proposals.  Those
    are evidence for review, not permission to recommend a correction.
    """
    proposals = (alignment_proposals or {}).get(item.get("station_id")) or []
    if not proposals:
        return False
    verified = [proposal for proposal in proposals if str(proposal.get("status", "")).lower() in {"verified", "approved", "applied"}]
    if not verified:
        return False
    item_rows = _affected_rows(item)
    proposal_rows = {_row for proposal in verified for _row in [proposal.get("source_row_number")] if _row is not None}
    if item_rows and not item_rows.issubset(proposal_rows):
        return False
    item_offset = item.get("observed_offset_seconds")
    offsets = [proposal.get("offset_seconds") for proposal in verified if proposal.get("offset_seconds") is not None]
    if item_offset is not None and offsets:
        try:
            if any(abs(float(offset) - float(item_offset)) > 1.0 for offset in offsets):
                return False
        except (TypeError, ValueError):
            return False
    item_lines = set(item.get("gps_source_line_references", []) or [])
    proposal_lines = {line for proposal in verified for line in proposal.get("supporting_gps_source_lines", []) or []}
    return not item_lines or bool(item_lines & proposal_lines)


def _family(item: dict[str, Any], clock_root_supported: bool) -> str:
    kind = str(item.get("anomaly_type", ""))
    if kind in {"DUPLICATE_IDENTICAL", "DUPLICATE_CONFLICTING"}:
        return "duplicate_identical" if kind == "DUPLICATE_IDENTICAL" else "duplicate_conflicting"
    if kind in {"GPS_CLOCK_OFFSET", "GPS_CLOCK_OFFSET_TRANSIENT"}:
        return "clock"
    if clock_root_supported and kind in {"BACKWARD_TIMESTAMP", "IRREGULAR_LOGGING_INTERVAL", "TIMESTAMP_GRID_MISMATCH", "MISSING_INTERVAL"}:
        return "clock"
    if kind in {"PHYSICAL_RANGE_VIOLATION", "SUSPICIOUS_RANGE", "SPIKE", "FLATLINE"}:
        return "sensor_value"
    return kind.lower() or "unclassified"


def _action(item: dict[str, Any], alignment_proposals: dict[str, list[dict[str, Any]]] | None = None) -> str | None:
    kind = str(item.get("anomaly_type", ""))
    evidence = item.get("evidence") or {}
    if kind == "DUPLICATE_IDENTICAL":
        return "exclude"
    if kind == "PHYSICAL_RANGE_VIOLATION":
        return "exclude"
    if kind in {"SPIKE", "FLATLINE"} and not evidence.get("provisional"):
        return "exclude"
    if kind in {"GPS_FIX_FAILURE", "GPS_CHECKSUM_FAILURE", "GPS_MALFORMED_RECORD", "GPS_COORDINATE_INVALID"}:
        return "exclude"
    verified_alignment = _alignment_is_verified(item, alignment_proposals)
    if kind == "GPS_CLOCK_OFFSET" and verified_alignment and evidence.get("persistent") and evidence.get("classification") == "persistent":
        return "correct"
    if kind in {"GPS_LOCATION_INCONSISTENCY", "GPS_CLOCK_OFFSET", "GPS_CLOCK_OFFSET_TRANSIENT"}:
        return "keep"
    if kind == "NORMALIZATION_ISSUE":
        return "exclude" if evidence.get("kind") in {"invalid_numeric", "malformed_timestamp", "timezone_offset_unsupported"} else "keep" if evidence.get("kind") == "missing_value" else None
    if kind in {"SUSPICIOUS_RANGE", "BACKWARD_TIMESTAMP", "IRREGULAR_LOGGING_INTERVAL", "TIMESTAMP_GRID_MISMATCH", "MISSING_INTERVAL", "RAINFALL_SEQUENCE"}:
        return "keep"
    if kind == "DUPLICATE_CONFLICTING":
        return None
    return None


def _issue(item: dict[str, Any]) -> str:
    names = {
        "DUPLICATE_IDENTICAL": "Redundant identical duplicate observations",
        "DUPLICATE_CONFLICTING": "Conflicting duplicate timestamps require investigation",
        "PHYSICAL_RANGE_VIOLATION": "Physically invalid measurement",
        "SUSPICIOUS_RANGE": "Measurement outside the provisional screening range",
        "SPIKE": "Sudden sensor spike",
        "FLATLINE": "Persistent sensor flatline",
        "GPS_FIX_FAILURE": "Invalid GPS fix",
        "GPS_CHECKSUM_FAILURE": "Corrupted GPS sentence checksum",
        "GPS_MALFORMED_RECORD": "Malformed GPS record",
        "GPS_COORDINATE_INVALID": "Invalid GPS coordinates",
        "GPS_LOCATION_INCONSISTENCY": "GPS location differs from registered station location",
        "GPS_CLOCK_OFFSET": "Persistent logger clock offset supported by GPS",
        "GPS_CLOCK_OFFSET_TRANSIENT": "Temporary logger clock offset",
        "MISSING_INTERVAL": "Missing expected weather observations",
        "BACKWARD_TIMESTAMP": "Backward timestamp sequence",
        "IRREGULAR_LOGGING_INTERVAL": "Irregular logging interval",
        "NORMALIZATION_ISSUE": "Invalid or missing normalized value",
        "RAINFALL_SEQUENCE": "Consecutive rainfall sequence requiring investigation",
    }
    return names.get(str(item.get("anomaly_type")), str(item.get("anomaly_type", "Unclassified anomaly")).replace("_", " ").capitalize())


def _note(items: list[dict[str, Any]], action: str | None) -> str:
    first = items[0]
    rows = sorted({row for item in items for row in item.get("affected_records", []) if row is not None})
    lines = sorted({line for item in items for line in item.get("gps_source_line_references", []) if line is not None})
    evidence = [item.get("evidence") or {} for item in items]
    kind = str(first.get("anomaly_type", "")).upper()
    kinds = {str(item.get("anomaly_type", "")).upper() for item in items}
    facts = []
    if kind == "DUPLICATE_IDENTICAL":
        duplicate_counts = [value.get("duplicate_count") for value in evidence if value.get("duplicate_count") is not None]
        extra_counts = [value.get("extra_duplicate_rows") for value in evidence if value.get("extra_duplicate_rows") is not None]
        redundant = sum(extra_counts) if extra_counts else sum(max(0, int(count) - 1) for count in duplicate_counts) if duplicate_counts else len(items)
        facts.append(f"{redundant} redundant identical records across {len(items)} detection events ({len(rows)} source rows in duplicate groups)")
    elif kinds.intersection({"PHYSICAL_RANGE_VIOLATION", "SUSPICIOUS_RANGE"}) and "SPIKE" in kinds:
        observations = [observation for value in evidence for observation in value.get("observations", [])]
        observed = [observation.get("observed_value") for observation in observations if observation.get("observed_value") is not None]
        candidates = [candidate for value in evidence for candidate in value.get("candidates", [])]
        deviations = [candidate.get("deviation") for candidate in candidates if candidate.get("deviation") is not None]
        facts.append(f"overlapping screening/spike evidence for observed values {observed[:5]}" + (" and more" if len(observed) > 5 else ""))
        if deviations:
            facts.append(f"maximum spike deviation {max(deviations):g}")
    elif kind in {"PHYSICAL_RANGE_VIOLATION", "SUSPICIOUS_RANGE"}:
        observations = [observation for value in evidence for observation in value.get("observations", [])]
        observed = [observation.get("observed_value") for observation in observations if observation.get("observed_value") is not None]
        facts.append(f"observed values {observed[:5]}" + (" and more" if len(observed) > 5 else ""))
    elif kind == "SPIKE":
        candidates = [candidate for value in evidence for candidate in value.get("candidates", [])]
        deviations = [candidate.get("deviation") for candidate in candidates if candidate.get("deviation") is not None]
        facts.append(f"{len(candidates)} sudden deviation(s)" + (f", maximum deviation {max(deviations):g}" if deviations else ""))
    elif kind == "FLATLINE":
        values = [value for value in evidence if value.get("representative_value") is not None]
        if values:
            actual_durations = [duration for item in items if (duration := _actual_duration_minutes(item)) is not None]
            actual_duration = max(actual_durations) if actual_durations else None
            minimum_duration = values[0].get("minimum_duration_minutes")
            detail = f" for {actual_duration:g} minutes" if actual_duration is not None else ""
            if minimum_duration is not None:
                detail += f" (minimum detection requirement {minimum_duration:g} minutes)"
            facts.append(f"constant value near {values[0]['representative_value']:g}{detail}")
    elif "LOCATION" in kind:
        distances = [distance for value in evidence for distance in value.get("distances_m", [])]
        distances.extend(value.get("distance_m") for value in evidence if value.get("distance_m") is not None)
        distances.extend(value.get("max_distance_m") for value in evidence if value.get("max_distance_m") is not None)
        facts.append(f"GPS distance from registered location up to {max(distances):g} m" if distances else "GPS coordinates disagreed with station metadata")
    elif "FIX" in kind or "CHECKSUM" in kind or "MALFORMED" in kind:
        facts.append("GPS-only evidence; associated weather measurements remain retained")
    elif kind == "MISSING_INTERVAL":
        missing = [value.get("missing_observations") for value in evidence if value.get("missing_observations") is not None]
        missing_duration = [value.get("missing_duration_minutes") for value in evidence if value.get("missing_duration_minutes") is not None]
        gap_duration = [value.get("observed_gap_duration_minutes") for value in evidence if value.get("observed_gap_duration_minutes") is not None]
        facts.append(f"{missing[0] if missing else 'unknown number of'} observations missing")
        if missing_duration:
            facts.append(f"missing duration {missing_duration[0]:g} minutes")
        if gap_duration:
            facts.append(f"observed gap duration {gap_duration[0]:g} minutes")
    elif "CLOCK" in kind or kind in {"BACKWARD_TIMESTAMP", "IRREGULAR_LOGGING_INTERVAL", "TIMESTAMP_GRID_MISMATCH"}:
        facts.append("GPS-backed timestamp evidence" if action == "correct" else "clock or timestamp issue retained without an unverified correction")
        medians = [value.get("median_offset_seconds") for value in evidence if value.get("median_offset_seconds") is not None]
        if medians:
            facts.append(f"median observed offset {medians[0]:g} seconds")
    elif kind == "NORMALIZATION_ISSUE":
        issue_kind = evidence[0].get("kind", "invalid value")
        original = [item.get("original_value") for item in items if item.get("original_value") is not None]
        facts.append(f"normalization issue: {issue_kind}" + (f", original value {original[0]}" if original else ""))
    else:
        facts.append(f"{len(items)} detections consolidated")
    if rows:
        row_label = "associated weather rows" if _is_gps(first) and first.get("channel") == "metadata" else "unique affected weather rows"
        facts.append(f"{len(rows)} {row_label}")
        if len(rows) <= 12:
            facts.append(f"source rows {rows}")
        else:
            facts.append(f"source rows {rows[:6]} and {len(rows) - 6} more")
    if lines:
        facts.append(f"GPS source lines {lines[:8]}" + (" and more" if len(lines) > 8 else ""))
    offset = next((item.get("observed_offset_seconds") for item in items if item.get("observed_offset_seconds") is not None), None)
    if offset is not None:
        facts.append(f"observed offset {offset:g} seconds")
    thresholds = []
    for evidence_item in evidence:
        for observation in evidence_item.get("observations", []):
            threshold = (observation.get("violated_threshold") or {}).get("threshold")
            if threshold is not None:
                thresholds.append(threshold)
    if thresholds:
        facts.append(f"violated threshold {thresholds[0]}")
    durations = [duration for item in items if (duration := _actual_duration_minutes(item)) is not None]
    if durations and max(durations) > 0:
        facts.append(f"affected duration {max(durations):g} minutes")
    if action == "exclude" and first.get("anomaly_type") == "DUPLICATE_IDENTICAL":
        facts.append("retain one original observation per timestamp and exclude only redundant records")
    elif action == "correct":
        facts.append("apply the supported GPS-derived offset to timestamp values only in a downstream derived copy; originals remain unchanged")
    elif action == "exclude" and "SPIKE" in kinds:
        facts.append("exclude only the affected sensor measurement; the overlapping provisional screening evidence is retained in the audit trail")
    elif action == "keep":
        if kind == "MISSING_INTERVAL":
            facts.append("retain the original dataset and report the gap; no observations are fabricated")
        elif _is_gps(first) and "LOCATION" in kind:
            facts.append("retain weather measurements; only the GPS location finding remains unresolved")
        elif "CLOCK" in kind or kind in {"BACKWARD_TIMESTAMP", "IRREGULAR_LOGGING_INTERVAL", "TIMESTAMP_GRID_MISMATCH"}:
            facts.append("retain original timestamps; no correction is recommended because the supplied alignment is not verified")
        elif kind == "SUSPICIOUS_RANGE":
            facts.append("retain the measurement pending investigation because screening evidence is not proof of invalidity")
        else:
            facts.append("retain the original record without imputation or modification")
    elif action is None:
        facts.append("retain for review because existing evidence does not support an automatic decision")
    return "; ".join(facts) + "."


def _overlap_or_adjacent(left: dict[str, Any], right: dict[str, Any], interval_minutes: float) -> bool:
    left_end, right_start = _parse_time(left.get("end_utc")), _parse_time(right.get("start_utc"))
    if not left_end or not right_start:
        return False
    return right_start <= left_end + timedelta(minutes=interval_minutes)


def _intervals_overlap(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_start, left_end = _parse_time(left.get("start_utc")), _parse_time(left.get("end_utc"))
    right_start, right_end = _parse_time(right.get("start_utc")), _parse_time(right.get("end_utc"))
    return bool(left_start and left_end and right_start and right_end and left_start <= right_end and right_start <= left_end)


def _compatible(left: dict[str, Any], right: dict[str, Any], interval_minutes: float) -> bool:
    if left["station_id"] != right["station_id"] or left["channel"] != right["channel"] or left["family"] != right["family"]:
        return False
    if left["family"] == "duplicate_conflicting" and left.get("issue") != right.get("issue"):
        return False
    kinds = {str(left.get("anomaly_type", "")), str(right.get("anomaly_type", ""))}
    if kinds == {"SPIKE", "SUSPICIOUS_RANGE"}:
        return bool(_affected_rows(left) & _affected_rows(right)) and _intervals_overlap(left, right)
    if left["action"] != right["action"]:
        return False
    return _overlap_or_adjacent(left, right, interval_minutes)


def _group_action(group: list[dict[str, Any]]) -> str:
    actions = {item.get("action") for item in group}
    kinds = {str(item.get("anomaly_type", "")) for item in group}
    if "correct" in actions and actions <= {"correct"}:
        return "correct"
    if "exclude" in actions and kinds.intersection({"SPIKE", "FLATLINE", "PHYSICAL_RANGE_VIOLATION", "DUPLICATE_IDENTICAL"}):
        return "exclude"
    if "keep" in actions:
        return "keep"
    return next(iter(actions - {None}), "keep")


def _group_issue(group: list[dict[str, Any]]) -> str:
    kinds = {str(item.get("anomaly_type", "")) for item in group}
    if "GPS_CLOCK_OFFSET" in kinds:
        return "Persistent logger clock offset supported by GPS"
    if kinds == {"SPIKE", "SUSPICIOUS_RANGE"}:
        return "Sudden sensor spike with overlapping provisional range evidence"
    return group[0]["issue"]


def _prepare(items: list[dict[str, Any]], metadata: dict[str, dict[str, Any]], alignment_proposals: dict[str, list[dict[str, Any]]] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    exact_seen = set()
    kept_by_fingerprint: dict[tuple[Any, ...], dict[str, Any]] = {}
    prepared = []
    duplicate_links = []
    exact_duplicates = 0
    gps_clock_by_station: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if item.get("anomaly_type") == "GPS_CLOCK_OFFSET":
            gps_clock_by_station.setdefault(item.get("station_id"), []).append(item)
    for item in items:
        station_id = item.get("station_id")
        channel = _channel(item)
        family = _family(item, bool(gps_clock_by_station.get(station_id)))
        related_clock_symptom = item.get("anomaly_type") in {"BACKWARD_TIMESTAMP", "IRREGULAR_LOGGING_INTERVAL", "TIMESTAMP_GRID_MISMATCH", "MISSING_INTERVAL", "DUPLICATE_CONFLICTING"}
        related_clock_event = any(_intervals_overlap(item, clock) for clock in gps_clock_by_station.get(station_id, []))
        alignment_supported = _alignment_is_verified(item, alignment_proposals)
        action = "correct" if related_clock_symptom and item.get("anomaly_type") != "DUPLICATE_CONFLICTING" and related_clock_event and alignment_supported else _action(item, alignment_proposals)
        if related_clock_symptom and related_clock_event:
            family = "clock"
            channel = "timestamp_utc"
        # Keep different detector types available for Level 2 consolidation;
        # only identical detector records are exact duplicates.
        fingerprint = (station_id, channel, family, item.get("anomaly_type"), _minute(item.get("start_utc")), _minute(item.get("end_utc")), tuple(sorted(item.get("affected_records", []))), tuple(sorted(item.get("gps_source_line_references", []) or [])))
        if fingerprint in exact_seen:
            exact_duplicates += 1
            duplicate_links.append({"anomaly_id": item.get("_source_anomaly_id"), "duplicate_of": kept_by_fingerprint[fingerprint].get("_source_anomaly_id")})
            kept_by_fingerprint[fingerprint].setdefault("_consolidated_anomaly_ids", []).append(item.get("_source_anomaly_id"))
            continue
        exact_seen.add(fingerprint)
        prepared_item = {**item, "station_id": station_id, "channel": channel, "family": family, "action": action, "issue": _issue(item), "start_utc": _minute(item.get("start_utc")), "end_utc": _minute(item.get("end_utc")), "_consolidated_anomaly_ids": [item.get("_source_anomaly_id")]}
        prepared.append(prepared_item)
        kept_by_fingerprint[fingerprint] = prepared_item
    return prepared, duplicate_links, {"exact_duplicates_removed": exact_duplicates}


def generate_flags(detection_file: str | Path, output_file: str | Path, station_metadata: Any = None, alignment_proposals: dict[str, list[dict[str, Any]]] | None = None, artifact_dir: str | Path | None = None) -> dict[str, Any]:
    """Generate validated flags.csv and an unresolved review file."""
    raw_items, source = _load_records(detection_file)
    metadata = _metadata_map(station_metadata)
    prepared, duplicate_links, accounting = _prepare(raw_items, metadata, alignment_proposals)
    groups: list[list[dict[str, Any]]] = []
    unresolved: list[dict[str, Any]] = []
    for item in sorted(prepared, key=lambda value: (str(value.get("station_id")), str(value.get("channel")), str(value.get("family")), value.get("start_utc") or "9999")):
        if item["action"] is None or not item.get("start_utc") or not item.get("end_utc"):
            unresolved.append(item)
            continue
        interval = _interval_minutes(item["station_id"], metadata)
        target = next((group for group in groups if _compatible(group[-1], item, interval)), None)
        if target is None:
            groups.append([item])
        else:
            target.append(item)
    consolidated_detections = sum(max(0, len(group) - 1) for group in groups)
    multiple_detector_consolidated = sum(max(0, len({item.get("anomaly_type") for item in group}) - 1) for group in groups)
    root_cause_consolidated = sum(1 for group in groups if group and group[0].get("family") == "clock" and len({item.get("anomaly_type") for item in group}) > 1)
    accounting.update({
        "multiple_detector_events_consolidated": multiple_detector_consolidated,
        "consecutive_or_overlapping_intervals_consolidated": consolidated_detections,
        "root_cause_events_consolidated": root_cause_consolidated,
    })
    flag_records = []
    for group in groups:
        first = group[0]
        action = _group_action(group)
        source_ids = sorted({source_id for item in group for source_id in item.get("_consolidated_anomaly_ids", []) if source_id})
        flag_records.append({
            "source_ids": source_ids,
            "station_id": first["station_id"],
            "channel": first["channel"],
            "start_utc": min(item["start_utc"] for item in group),
            "end_utc": max(item["end_utc"] for item in group),
            "issue": _group_issue(group),
            "action": action,
            "note": _note(group, action),
        })
    flag_records.sort(key=lambda item: (item["station_id"], item["channel"], item["issue"], item["start_utc"]))
    flags = [{key: value for key, value in record.items() if key != "source_ids"} for record in flag_records]
    for flag in flags:
        if flag["action"] not in VALID_ACTIONS:
            raise ValueError(f"unsupported flag action: {flag['action']}")
        if _parse_time(flag["start_utc"]) > _parse_time(flag["end_utc"]):
            raise ValueError("flag start_utc occurs after end_utc")
    fingerprints = {(flag["station_id"], flag["channel"], flag["start_utc"], flag["end_utc"], flag["issue"], flag["action"]) for flag in flags}
    if len(fingerprints) != len(flags):
        raise ValueError("duplicate flags detected before writing output")
    output_path = Path(output_file)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path = Path(artifact_dir) if artifact_dir is not None else output_path.parent
    artifact_path.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FLAG_COLUMNS)
        writer.writeheader()
        writer.writerows(flags)
    review_entries = []
    for index, item in enumerate(unresolved, start=1):
        review_entries.append({"review_id": f"REVIEW-{index:06d}", "anomaly_ids": item.get("_consolidated_anomaly_ids", [item.get("_source_anomaly_id")]), "station_id": item.get("station_id"), "channel": item.get("channel"), "issue": item.get("issue"), "start_utc": item.get("start_utc"), "end_utc": item.get("end_utc"), "affected_records": item.get("affected_records", []), "gps_source_line_references": item.get("gps_source_line_references", []), "evidence": item.get("evidence", {}), "reason": "No evidence-supported exclude, correct, or keep action was available."})
    review_path = artifact_path / "flags_review.json"
    review_path.write_text(json.dumps({"unresolved": review_entries, "source": str(source)}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    action_counts = {action: sum(flag["action"] == action for flag in flags) for action in sorted(VALID_ACTIONS)}
    station_counts = {station: sum(flag["station_id"] == station for flag in flags) for station in sorted({flag["station_id"] for flag in flags})}
    source_ids = [item.get("_source_anomaly_id") for item in raw_items]
    raw_by_id = {item.get("_source_anomaly_id"): item for item in raw_items}
    audit_map = {}
    for flag_index, record in enumerate(flag_records, start=1):
        for anomaly_id in record["source_ids"]:
            source_item = raw_by_id.get(anomaly_id, {})
            audit_map[anomaly_id] = {
                "status": "flag", "flag_index": flag_index, "flag_file": str(output_path),
                "station_id": source_item.get("station_id"),
                "anomaly_type": source_item.get("anomaly_type"),
                "affected_records": source_item.get("affected_records", []),
                "gps_source_line_references": source_item.get("gps_source_line_references", []),
            }
    for review_index, entry in enumerate(review_entries, start=1):
        for anomaly_id in entry["anomaly_ids"]:
            source_item = raw_by_id.get(anomaly_id, {})
            audit_map[anomaly_id] = {
                "status": "review", "review_id": entry["review_id"], "review_index": review_index,
                "station_id": source_item.get("station_id"),
                "anomaly_type": source_item.get("anomaly_type"),
                "affected_records": source_item.get("affected_records", []),
                "gps_source_line_references": source_item.get("gps_source_line_references", []),
            }
    for link in duplicate_links:
        source_item = raw_by_id.get(link["anomaly_id"], {})
        audit_map[link["anomaly_id"]] = {
            "status": "duplicate_consolidated", "duplicate_of": link["duplicate_of"],
            "station_id": source_item.get("station_id"),
            "anomaly_type": source_item.get("anomaly_type"),
            "affected_records": source_item.get("affected_records", []),
            "gps_source_line_references": source_item.get("gps_source_line_references", []),
        }
    audit = {"input_source": str(source), "records": [{"anomaly_id": anomaly_id, **audit_map.get(anomaly_id, {"status": "unaccounted"})} for anomaly_id in source_ids], "duplicate_links": duplicate_links}
    audit_path = artifact_path / "flags_audit.json"
    audit_path.write_text(json.dumps(audit, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    unaccounted = sum(record["status"] == "unaccounted" for record in audit["records"])
    if unaccounted:
        raise ValueError(f"{unaccounted} input anomaly detections were not accounted for")
    summary = {**accounting, "input_anomalies": len(raw_items), "unresolved_detections": len(review_entries), "unresolved_input_detections": sum(len(entry["anomaly_ids"]) for entry in review_entries), "final_flags": len(flags), "action_counts": action_counts, "station_flag_counts": station_counts, "output_file": str(output_path), "audit_file": str(audit_path)}
    (artifact_path / "flags_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary

"""Configurable, non-destructive temporal anomaly detection."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import math
from statistics import median, pstdev
from typing import Any, Iterable


TIMESTAMP_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f")


def _dt(record: dict[str, Any]) -> datetime | None:
    value = (record.get("values") or {}).get("timestamp_utc")
    if not value:
        return None
    for fmt in TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(str(value), fmt)
        except (TypeError, ValueError):
            pass
    return None


def _format_dt(value: datetime | None) -> str | None:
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


def _float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _distance(a: float, b: float, circular: bool) -> float:
    difference = abs(a - b)
    return min(difference, 360.0 - difference) if circular else difference


def _signed_delta(a: float, b: float, circular: bool) -> float:
    return ((a - b + 180.0) % 360.0) - 180.0 if circular else a - b


def _mad(values: Iterable[float]) -> float:
    values = list(values)
    if not values:
        return 0.0
    centre = median(values)
    return median([abs(value - centre) for value in values])


def _mad_from_baseline(values: Iterable[float], baseline: float, circular: bool) -> float:
    """Median absolute deviation from the already-selected baseline.

    For circular channels the distance is the shortest angular distance.  The
    baseline is not re-estimated from the distances, which avoids applying
    MAD twice and under/overstating local variability.
    """
    return median([_distance(value, baseline, circular) for value in values]) if values else 0.0


def _circular_median(values: list[float]) -> float:
    """Return the observed angle minimizing total circular distance."""
    if not values:
        return 0.0
    return min(values, key=lambda candidate: sum(_distance(candidate, value, True) for value in values))


def _event(station_id: str, channel: str, anomaly_type: str, rule_id: str, records: list[dict[str, Any]], *, evidence: dict[str, Any], severity: str = "warning", confidence: float = 0.5, start: datetime | None = None, end: datetime | None = None) -> dict[str, Any]:
    start = start or _dt(records[0])
    end = end or _dt(records[-1])
    return {
        "station_id": station_id,
        "channel": channel,
        "start_utc": _format_dt(start),
        "end_utc": _format_dt(end),
        "anomaly_type": anomaly_type,
        "original_value": (records[0].get("original_values") or {}).get(channel),
        "affected_records": [record.get("source_row_number") for record in records],
        "affected_row_references": [record.get("source_row_number") for record in records],
        "affected_observations": len(records),
        "duration_minutes": (end - start).total_seconds() / 60 if start and end else 0,
        "rule_id": rule_id,
        "severity": severity,
        "confidence": round(max(0.0, min(1.0, confidence)), 3),
        "candidate_status": evidence.get("candidate_status", "confirmed"),
        "evidence": evidence,
        "action": "PENDING",
        "decision_status": "pending",
    }


def _contiguous_segments(records: list[dict[str, Any]], interval_minutes: float) -> list[list[dict[str, Any]]]:
    if not records:
        return []
    segments: list[list[dict[str, Any]]] = [[records[0]]]
    expected_seconds = interval_minutes * 60
    for record in records[1:]:
        left, right = _dt(segments[-1][-1]), _dt(record)
        if left and right and (right - left).total_seconds() == expected_seconds:
            segments[-1].append(record)
        else:
            segments.append([record])
    return segments


def _eligible_records(station: dict[str, Any], channel: str, ineligible_cells: set[tuple[Any, str]], structural_anomalies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return one record per timestamp, excluding invalid/conflicting readings."""
    conflicting_timestamps = {
        anomaly.get("start_utc")
        for anomaly in structural_anomalies
        if anomaly.get("anomaly_type") in {"DUPLICATE_CONFLICTING", "BACKWARD_TIMESTAMP", "MISSING_INTERVAL", "conflicting_duplicate", "backward_timestamp", "missing_interval"}
    }
    by_timestamp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in station.get("records", []):
        timestamp = (record.get("values") or {}).get("timestamp_utc")
        value = _float((record.get("values") or {}).get(channel))
        if not timestamp or _dt(record) is None or value is None:
            continue
        if timestamp in conflicting_timestamps or (record.get("source_row_number"), channel) in ineligible_cells:
            continue
        by_timestamp[str(timestamp)].append(record)
    selected = []
    for timestamp, candidates in by_timestamp.items():
        snapshots = [_float((record.get("values") or {}).get(channel)) for record in candidates]
        if len(set(snapshots)) > 1:
            continue
        # Identical duplicates cannot add information to a temporal baseline.
        selected.append(min(candidates, key=lambda record: record.get("record_order", record.get("source_row_number", 0))))
    return sorted(selected, key=_dt)


def _values(records: list[dict[str, Any]], channel: str) -> list[float]:
    return [float(record["values"][channel]) for record in records]


def _baseline(values: list[float], circular: bool) -> float:
    return _circular_median(values) if circular else median(values)


def detect_spikes(station: dict[str, Any], channel: str, config: dict[str, Any], records: list[dict[str, Any]], interval_minutes: float) -> list[dict[str, Any]]:
    if not config.get("enabled", {}).get("spike", False) or len(records) < 3:
        return []
    window = max(3, int(config.get("rolling_window", 7)))
    radius = window // 2
    absolute_threshold = float(config.get("spike_delta", 0))
    mad_multiplier = float(config.get("mad_multiplier", 5))
    circular = bool(config.get("circular"))
    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for segment in _contiguous_segments(records, interval_minutes):
        if len(segment) < 3:
            continue
        times = [_dt(record) for record in segment]
        segment_values = _values(segment, channel)
        for index, value in enumerate(segment_values):
            left = max(0, index - radius)
            right = min(len(segment_values), index + radius + 1)
            neighbours = segment_values[left:index] + segment_values[index + 1:right]
            if len(neighbours) < 2:
                continue
            local_baseline = _baseline(neighbours, circular)
            local_mad = _mad_from_baseline(neighbours, local_baseline, circular)
            deviation = _distance(value, local_baseline, circular)
            previous_delta = _distance(value, segment_values[index - 1], circular) if index > 0 else 0
            next_delta = _distance(value, segment_values[index + 1], circular) if index + 1 < len(segment_values) else 0
            statistical_threshold = max(absolute_threshold, mad_multiplier * local_mad)
            if deviation < statistical_threshold or max(previous_delta, next_delta) < absolute_threshold:
                continue
            previous_baseline_distance = _distance(segment_values[index - 1], local_baseline, circular) if index > 0 else None
            next_baseline_distance = _distance(segment_values[index + 1], local_baseline, circular) if index + 1 < len(segment_values) else None
            recovered = (next_baseline_distance is not None and next_baseline_distance <= max(absolute_threshold / 2, mad_multiplier * local_mad)) or (previous_baseline_distance is not None and previous_baseline_distance <= max(absolute_threshold / 2, mad_multiplier * local_mad))
            boundary = index == 0 or index == len(segment) - 1
            consecutive_abnormal = next_baseline_distance is not None and next_baseline_distance >= statistical_threshold
            # Boundary candidates are retained when the available side gives
            # enough evidence, but explicitly remain provisional.
            # An abnormal run is retained as one event: an earlier member may
            # not yet have returned to baseline because the next reading is
            # itself abnormal.
            if not recovered and not boundary and not consecutive_abnormal:
                continue
            evidence = {
                "observed_value": value,
                "previous_reading": segment_values[index - 1] if index > 0 else None,
                "subsequent_reading": segment_values[index + 1] if index + 1 < len(segment_values) else None,
                "rolling_median": local_baseline,
                "deviation": deviation,
                "mad": local_mad,
                "absolute_threshold": absolute_threshold,
                "mad_multiplier": mad_multiplier,
                "returned_to_baseline": recovered,
                "boundary_observation": boundary,
                "consecutive_abnormal": consecutive_abnormal,
                "provisional": (boundary or consecutive_abnormal) and not recovered,
                "timestamp": _format_dt(times[index]),
            }
            candidates.append((segment[index], evidence))
    if not candidates:
        return []
    candidates.sort(key=lambda pair: _dt(pair[0]))
    events = []
    current_records: list[dict[str, Any]] = []
    current_evidence: list[dict[str, Any]] = []
    previous_time = None
    for record, evidence in candidates:
        current_time = _dt(record)
        if current_records and (not previous_time or not current_time or (current_time - previous_time).total_seconds() != interval_minutes * 60):
            events.append(_event(station["station_id"], channel, "SPIKE", f"TEMPORAL-{channel.upper()}-SPIKE", current_records, evidence={"candidates": current_evidence, "thresholds": {"absolute": absolute_threshold, "mad_multiplier": mad_multiplier}}, confidence=0.85 if all(item["returned_to_baseline"] for item in current_evidence) else 0.55))
            current_records, current_evidence = [], []
        current_records.append(record)
        current_evidence.append(evidence)
        previous_time = current_time
    if current_records:
        events.append(_event(station["station_id"], channel, "SPIKE", f"TEMPORAL-{channel.upper()}-SPIKE", current_records, evidence={"candidates": current_evidence, "thresholds": {"absolute": absolute_threshold, "mad_multiplier": mad_multiplier}}, confidence=0.85 if all(item["returned_to_baseline"] for item in current_evidence) else 0.55))
    return events


def _solar_elevation(station: dict[str, Any], timestamp: datetime) -> float | None:
    """Approximate solar elevation from station coordinates and UTC time."""
    values = _metadata_values(station)
    try:
        latitude = float(values.get("lat"))
        longitude = float(values.get("lon"))
        if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            return None
    except (TypeError, ValueError):
        return None
    day = timestamp.timetuple().tm_yday
    hour = timestamp.hour + timestamp.minute / 60 + timestamp.second / 3600
    gamma = 2 * math.pi / 365 * (day - 1 + (hour - 12) / 24)
    declination = 0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma) - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma) - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma)
    equation_of_time = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma) - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    solar_minutes = hour * 60 + equation_of_time + 4 * longitude
    hour_angle = math.radians(solar_minutes / 4 - 180)
    lat = math.radians(latitude)
    return math.degrees(math.asin(math.sin(lat) * math.sin(declination) + math.cos(lat) * math.cos(declination) * math.cos(hour_angle)))


def _is_nighttime(station: dict[str, Any], timestamp: datetime, config: dict[str, Any]) -> bool | None:
    elevation = _solar_elevation(station, timestamp)
    if elevation is None:
        return None
    return elevation <= float(config.get("night_solar_elevation_deg", -6))


def detect_flatlines(station: dict[str, Any], channel: str, config: dict[str, Any], records: list[dict[str, Any]], interval_minutes: float) -> list[dict[str, Any]]:
    if not config.get("enabled", {}).get("flatline", False) or not records:
        return []
    tolerance = float(config.get("flatline_tolerance", 0))
    minimum_samples = int(config.get("flatline_min_samples", 1))
    circular = bool(config.get("circular"))
    events = []
    for segment in _contiguous_segments(records, interval_minutes):
        run: list[dict[str, Any]] = []
        run_values: list[float] = []
        anchor = None
        for record in segment + [None]:
            value = _float((record or {}).get("values", {}).get(channel)) if record else None
            within = bool(run and value is not None and _distance(value, anchor, circular) <= tolerance)
            if record is not None and (not run or within):
                run.append(record)
                run_values.append(value)
                anchor = anchor if anchor is not None else value
                continue
            if len(run) >= minimum_samples:
                start, end = _dt(run[0]), _dt(run[-1])
                zero_value = max(abs(item) for item in run_values) <= tolerance
                nighttime = [_is_nighttime(station, _dt(item), config) for item in run if _dt(item)] if channel == "ghi_wm2" and zero_value else []
                daylight_count = sum(item is False for item in nighttime)
                unknown_count = sum(item is None for item in nighttime)
                naturally_constant = zero_value and (channel == "rain_mm" or channel == "wind_kmh" or (channel == "ghi_wm2" and daylight_count == 0 and unknown_count == 0))
                if not naturally_constant:
                    relevant_records = run
                    if channel == "ghi_wm2" and zero_value:
                        # Twilight and nighttime zeros are expected.  Only
                        # illuminated observations are counted as suspicious.
                        relevant_records = [item for item in run if _is_nighttime(station, _dt(item), config) is False]
                        if len(relevant_records) < minimum_samples:
                            run = [record] if record is not None else []
                            run_values = [value] if value is not None else []
                            anchor = value
                            continue
                    readings = list(run_values)
                    events.append(_event(station["station_id"], channel, "FLATLINE", f"TEMPORAL-{channel.upper()}-FLATLINE", relevant_records, evidence={"representative_value": median(readings), "minimum_value": min(readings), "maximum_value": max(readings), "standard_deviation": pstdev(readings) if len(readings) > 1 else 0.0, "tolerance": tolerance, "minimum_samples": minimum_samples, "minimum_duration_minutes": (minimum_samples - 1) * interval_minutes, "daylight_zero_observations": daylight_count, "nighttime_zero_observations": len(nighttime) - daylight_count - unknown_count, "unknown_solar_context_observations": unknown_count, "natural_condition": "daylight_zero_irradiance_candidate" if channel == "ghi_wm2" and zero_value and daylight_count else None, "provisional": bool(channel == "ghi_wm2" and zero_value and (daylight_count or unknown_count))}, confidence=0.9 if not (channel == "ghi_wm2" and zero_value) else 0.65))
            run = [record] if record is not None else []
            run_values = [value] if value is not None else []
            anchor = value
    return events


def detect_rainfall_sequences(station: dict[str, Any], config: dict[str, Any], records: list[dict[str, Any]], interval_minutes: float) -> list[dict[str, Any]]:
    """Register consecutive rainfall bursts for investigation as one candidate."""
    minimum_samples = int(config.get("rain_sequence_min_samples", 0))
    minimum_total = float(config.get("rain_sequence_min_total_mm", 0))
    if minimum_samples <= 0 or minimum_total <= 0:
        return []
    events = []
    for segment in _contiguous_segments(records, interval_minutes):
        run = []
        for record in segment + [None]:
            value = _float((record or {}).get("values", {}).get("rain_mm")) if record else None
            if record is not None and value is not None and value > 0:
                run.append(record)
                continue
            if len(run) >= minimum_samples and sum(_float(item["values"]["rain_mm"]) or 0 for item in run) >= minimum_total:
                events.append(_event(station["station_id"], "rain_mm", "RAINFALL_SEQUENCE", "TEMPORAL-RAINFALL-SEQUENCE", run, evidence={"total_rain_mm": sum(float(item["values"]["rain_mm"]) for item in run), "minimum_samples": minimum_samples, "minimum_total_mm": minimum_total, "candidate_status": "provisional", "natural_weather_event_possible": True}, severity="warning", confidence=0.4))
            run = [record] if record is not None and value is not None and value > 0 else []
    return events


def _persistent_candidate(segment: list[dict[str, Any]], index: int, channel: str, config: dict[str, Any], interval_minutes: float) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    window = int(config.get("shift_window", 0))
    minimum_samples = int(config.get("shift_min_samples", 0))
    threshold = float(config.get("shift_threshold", 0))
    mad_multiplier = float(config.get("shift_mad_multiplier", 3))
    if index < window or index + window + minimum_samples > len(segment):
        return None
    before = segment[index - window:index]
    after = segment[index:index + window]
    before_values = _values(before, channel)
    after_values = _values(after, channel)
    circular = bool(config.get("circular"))
    old_baseline = _baseline(before_values, circular)
    new_baseline = _baseline(after_values, circular)
    signed_shift = _signed_delta(new_baseline, old_baseline, circular)
    shift_magnitude = abs(signed_shift)
    before_mad = _mad_from_baseline(before_values, old_baseline, circular)
    after_mad = _mad_from_baseline(after_values, new_baseline, circular)
    robust_threshold = max(threshold, mad_multiplier * max(before_mad, after_mad))
    if shift_magnitude < robust_threshold:
        return None
    persistence = segment[index:index + minimum_samples]
    persistence_values = _values(persistence, channel)
    if sum(_distance(value, new_baseline, circular) <= max(threshold / 2, after_mad * mad_multiplier) for value in persistence_values) < minimum_samples * 0.8:
        return None
    return {"index": index, "old_baseline": old_baseline, "new_baseline": new_baseline, "signed_shift": signed_shift, "shift_magnitude": shift_magnitude, "before_mad": before_mad, "after_mad": after_mad, "threshold": threshold, "robust_threshold": robust_threshold}, persistence


def _cross_station_residual_context(station: dict[str, Any], channel: str, affected: list[dict[str, Any]], peer_stations: list[dict[str, Any]] | None, requirements: dict[str, Any]) -> dict[str, Any]:
    """Prepare future residual corroboration evidence; never confirms on one timestamp."""
    minimum_peers = int(requirements.get("minimum_peer_stations", 2))
    minimum_samples = int(requirements.get("minimum_common_samples", 12))
    affected_times = {_dt(record) for record in affected}
    peer_details = []
    for peer in peer_stations or []:
        peer_values = {_dt(record): _float((record.get("values") or {}).get(channel)) for record in peer.get("records", []) if _dt(record) is not None}
        common = [(timestamp, peer_values[timestamp]) for timestamp in affected_times if timestamp in peer_values and peer_values[timestamp] is not None]
        peer_details.append({"station_id": peer.get("station_id"), "common_samples": len(common)})
    corroborating_peers = [item for item in peer_details if item["common_samples"] >= minimum_samples]
    return {
        "available": len(corroborating_peers) >= minimum_peers,
        "corroborating_peer_count": len(corroborating_peers),
        "minimum_peer_stations": minimum_peers,
        "minimum_common_samples": minimum_samples,
        "single_timestamp_is_insufficient": True,
        "peer_details": peer_details,
        "method": "residual_baseline_pending_implementation",
    }


def detect_persistent_shifts(station: dict[str, Any], channel: str, config: dict[str, Any], records: list[dict[str, Any]], interval_minutes: float, peer_stations: list[dict[str, Any]] | None = None, corroboration_config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    if not config.get("enabled", {}).get("shift", False):
        return []
    candidates = []
    for segment in _contiguous_segments(records, interval_minutes):
        index = int(config.get("shift_window", 0))
        while index < len(segment):
            candidate = _persistent_candidate(segment, index, channel, config, interval_minutes)
            if candidate is None:
                index += 1
                continue
            info, persistence = candidate
            old_baseline = info["old_baseline"]
            circular = bool(config.get("circular"))
            recovery_samples = int(config.get("shift_recovery_samples", max(3, int(config.get("shift_min_samples", 3) // 3))))
            recovery_start = info["index"] + int(config.get("shift_min_samples", 1))
            recovery_index = None
            for probe in range(recovery_start, len(segment) - recovery_samples + 1):
                probe_values = _values(segment[probe:probe + recovery_samples], channel)
                if sum(_distance(value, old_baseline, circular) <= max(info["threshold"] / 2, info["before_mad"] * 3) for value in probe_values) >= recovery_samples * 0.8:
                    recovery_index = probe
                    break
            minimum_total_samples = int(config.get("shift_min_total_samples", config.get("shift_min_samples", 1)))
            # Without observed recovery, only the verified persistence window
            # is affected.  The unresolved tail is not automatically marked.
            end_index = recovery_index - 1 if recovery_index is not None else min(len(segment) - 1, info["index"] + minimum_total_samples - 1)
            affected = segment[info["index"]:end_index + 1]
            if len(affected) < minimum_total_samples:
                # A short baseline change that returns quickly is more likely
                # to be ordinary weather variability than a persistent shift.
                index = max(index + 1, recovery_index or end_index + 1)
                continue
            peer_support = _cross_station_residual_context(station, channel, affected, peer_stations, corroboration_config or {})
            evidence = {"previous_baseline": old_baseline, "new_baseline": info["new_baseline"], "shift_magnitude": info["shift_magnitude"], "direction": "up" if info["signed_shift"] > 0 else "down", "persistence_duration_minutes": (len(affected) - 1) * interval_minutes, "before_mad": info["before_mad"], "after_mad": info["after_mad"], "threshold": info["threshold"], "robust_threshold": info["robust_threshold"], "recovery_observed": recovery_index is not None, "recovery_timestamp": _format_dt(_dt(segment[recovery_index])) if recovery_index is not None else None, "observed_until": _format_dt(_dt(affected[-1])), "ongoing_unresolved": recovery_index is None, "cross_station_residual_context": peer_support, "candidate_status": "provisional", "provisional": True}
            candidates.append((affected, evidence))
            index = max(index + 1, end_index + 1)
    events = []
    for records_for_event, evidence in candidates:
        previous_evidence = events[-1]["evidence"] if events else None
        same_direction = previous_evidence and evidence.get("direction") == previous_evidence.get("direction")
        previous_magnitude = previous_evidence.get("shift_magnitude", 0) if previous_evidence else 0
        current_magnitude = evidence.get("shift_magnitude", 0)
        compatible_magnitude = previous_magnitude == 0 or current_magnitude == 0 or 0.5 <= current_magnitude / previous_magnitude <= 2.0
        temporally_continuous = events and _dt(records_for_event[0]) and _dt(events[-1]["_records"][-1]) and _dt(records_for_event[0]) <= _dt(events[-1]["_records"][-1]) + timedelta(minutes=interval_minutes)
        if events and same_direction and compatible_magnitude and temporally_continuous:
            events[-1]["_records"].extend(record for record in records_for_event if record not in events[-1]["_records"])
            events[-1]["evidence"].setdefault("merged_candidates", []).append(evidence)
            events[-1]["evidence"]["recovery_observed"] = events[-1]["evidence"].get("recovery_observed", False) or evidence.get("recovery_observed", False)
        else:
            events.append({"_records": list(records_for_event), "evidence": evidence})
    return [_event(station["station_id"], channel, "PERSISTENT_SHIFT", f"TEMPORAL-{channel.upper()}-SHIFT", item["_records"], evidence=item["evidence"], severity="warning", confidence=0.75 if item["evidence"].get("cross_station_residual_context", {}).get("available") else 0.55) for item in events]


def detect_drift_and_scale(station: dict[str, Any], channel: str, config: dict[str, Any], records: list[dict[str, Any]], interval_minutes: float) -> list[dict[str, Any]]:
    drift_config = config.get("drift", {})
    if not drift_config.get("enabled", False):
        return []
    window = int(drift_config.get("window", 36))
    if len(records) < window * 2:
        return []
    values = _values(records, channel)
    old = median(values[:window])
    new = median(values[-window:])
    additive = new - old
    threshold = float(drift_config.get("threshold", 0))
    events = []
    if abs(additive) >= threshold:
        events.append(_event(station["station_id"], channel, "GRADUAL_DRIFT", f"TEMPORAL-{channel.upper()}-DRIFT", records, evidence={"reference_baseline": old, "final_baseline": new, "additive_offset": additive, "threshold": threshold, "window_samples": window, "provisional": True}, confidence=0.45))
    ratio_threshold = float(drift_config.get("scale_ratio_threshold", 0.2))
    if abs(old) > 1e-9 and abs(new / old - 1) >= ratio_threshold:
        events.append(_event(station["station_id"], channel, "SCALE_CHANGE", f"TEMPORAL-{channel.upper()}-SCALE", records, evidence={"reference_baseline": old, "final_baseline": new, "scale_ratio": new / old, "scale_ratio_threshold": ratio_threshold, "provisional": True}, confidence=0.4))
    return events


def detect_station_anomalies_detailed(station: dict[str, Any], rules: dict[str, Any], physical_ineligible_cells: list[tuple[Any, str]] | None = None, structural_anomalies: list[dict[str, Any]] | None = None, peer_stations: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Run temporal detectors on clean, contiguous, station-scoped series."""
    try:
        interval_minutes = float(_metadata_values(station).get("logger_interval_min"))
        if not math.isfinite(interval_minutes) or interval_minutes <= 0:
            return []
    except (TypeError, ValueError):
        return []
    ineligible = set(physical_ineligible_cells or [])
    confirmed: list[dict[str, Any]] = []
    provisional: list[dict[str, Any]] = []
    corroboration_config = rules.get("candidate_classification", {}).get("persistent_shift", {})
    for channel, parameter in rules.get("channels", {}).items():
        config = rules.get(parameter, {})
        records = _eligible_records(station, channel, ineligible, structural_anomalies or [])
        confirmed.extend(detect_spikes(station, channel, config, records, interval_minutes))
        confirmed.extend(detect_flatlines(station, channel, config, records, interval_minutes))
        provisional.extend(detect_persistent_shifts(station, channel, config, records, interval_minutes, peer_stations, corroboration_config))
        provisional.extend(detect_drift_and_scale(station, channel, config, records, interval_minutes))
        if channel == "rain_mm":
            provisional.extend(detect_rainfall_sequences(station, config, records, interval_minutes))
    return {"confirmed": confirmed, "provisional": provisional}


def detect_station_anomalies(station: dict[str, Any], rules: dict[str, Any], physical_ineligible_cells: list[tuple[Any, str]] | None = None, structural_anomalies: list[dict[str, Any]] | None = None, peer_stations: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Compatibility wrapper returning both confirmed and provisional events."""
    detailed = detect_station_anomalies_detailed(station, rules, physical_ineligible_cells, structural_anomalies, peer_stations)
    return detailed["confirmed"] + detailed["provisional"]

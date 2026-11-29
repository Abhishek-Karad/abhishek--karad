#!/usr/bin/env python3
"""Run Phase 2 normalization and structural validation for a data pack."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from helper.loader import load_data_pack
from helper.normalizer import normalize_station
from helper.physical_validator import validate_rules, validate_station_physical
from helper.validator import validate_pack
from helper.anomaly_detector import detect_station_anomalies_detailed
from helper.gps_validator import validate_gps_station
from helper.flags_generator import generate_flags
from helper.report_generator import generate_report


def _load_station_json(loaded_dir: Path, station_ids: list[str]) -> list[dict[str, Any]]:
    stations = []
    for station_id in station_ids:
        path = loaded_dir / f"{station_id}.json"
        try:
            stations.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            # A station-level loader failure remains represented by the manifest;
            # validation can continue for all other stations.
            continue
    return stations


def run_checker(data_pack: Path, output_dir: Path) -> dict[str, Any]:
    return run_checker_with_rules(data_pack, output_dir, Path(__file__).parent / "config" / "rules.json")


def _standardize_anomalies(anomalies: list[dict[str, Any]], prefix: str = "ANOM") -> list[dict[str, Any]]:
    standardized = []
    for index, anomaly in enumerate(anomalies, start=1):
        item = dict(anomaly)
        item["anomaly_id"] = f"{prefix}-{index:06d}"
        item.setdefault("affected_records", item.get("affected_row_references", []))
        item.setdefault("affected_row_references", item.get("affected_records", []))
        item.setdefault("affected_observations", len(item["affected_records"]))
        item.setdefault("duration_minutes", 0)
        item.setdefault("severity", "warning")
        item["action"] = item.get("action", "PENDING").upper()
        item.setdefault("evidence", {})
        standardized.append(item)
    return standardized


def _summary_by_station(stations: list[dict[str, Any]], anomalies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_station: dict[str, list[dict[str, Any]]] = {station["station_id"]: [] for station in stations}
    for anomaly in anomalies:
        if anomaly.get("station_id") in by_station:
            by_station[anomaly["station_id"]].append(anomaly)
    summaries = []
    for station in stations:
        station_id = station["station_id"]
        items = by_station[station_id]
        gps_items = [item for item in items if item.get("anomaly_type", "").startswith("GPS_")]
        weather_items = [item for item in items if not item.get("anomaly_type", "").startswith("GPS_")]
        records = {(station_id, row) for item in weather_items for row in item.get("affected_records", []) if row is not None}
        cells = {(station_id, row, item.get("channel")) for item in weather_items for row in item.get("affected_records", []) if row is not None and item.get("channel") and not item.get("channel", "").startswith("gps") and item.get("channel") != "logger_clock"}
        source_timestamps = {record.get("source_row_number"): (record.get("values") or {}).get("timestamp_utc") for record in station.get("records", [])}
        gps_rows = {(station_id, row) for item in gps_items for row in item.get("affected_records", []) if row is not None}
        gps_timestamps = {source_timestamps.get(row) for _, row in gps_rows if source_timestamps.get(row) is not None}
        gps_sentences = {line for item in gps_items for line in item.get("gps_source_line_references", []) if line is not None}
        counts = {kind: sum(item.get("anomaly_type") == kind for item in items) for kind in ("PHYSICAL_RANGE_VIOLATION", "SUSPICIOUS_RANGE", "SPIKE", "FLATLINE", "PERSISTENT_SHIFT", "GRADUAL_DRIFT", "SCALE_CHANGE")}
        structural = station.get("validation_summary", {})
        summaries.append({
            "station_id": station_id,
            "physical_range_violation_events": counts["PHYSICAL_RANGE_VIOLATION"],
            "suspicious_range_events": counts["SUSPICIOUS_RANGE"],
            "spike_events": counts["SPIKE"],
            "flatline_events": counts["FLATLINE"],
            "persistent_shift_events": counts["PERSISTENT_SHIFT"],
            "gradual_drift_events": counts["GRADUAL_DRIFT"],
            "scale_change_events": counts["SCALE_CHANGE"],
            "gps_events": sum(item.get("anomaly_type", "").startswith("GPS_") for item in items),
            "affected_gps_sentences": len(gps_sentences),
            "gps_anomaly_events": len(gps_items),
            "gps_affected_weather_timestamps": len(gps_timestamps),
            "gps_affected_weather_observations": len(gps_rows),
            "gps_affected_weather_sensor_cells": 0,
            "total_anomaly_events": len(items),
            "weather_anomaly_events": len(weather_items),
            "unique_affected_observations": len(records),
            "unique_affected_sensor_cells": len(cells),
            "affected_channels": sorted({item["channel"] for item in weather_items if item.get("channel")}),
            "structural_duplicate_timestamps": structural.get("duplicate_timestamps", 0),
            "structural_missing_intervals": structural.get("missing_intervals", 0),
        })
    return summaries


def _provisional_summary_by_station(stations: list[dict[str, Any]], candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for station in stations:
        station_id = station["station_id"]
        items = [item for item in candidates if item.get("station_id") == station_id]
        rows = {(station_id, row) for item in items for row in item.get("affected_records", []) if row is not None}
        result.append({
            "station_id": station_id,
            "provisional_candidate_events": len(items),
            "provisional_affected_observations": len(rows),
            "provisional_affected_channels": sorted({item["channel"] for item in items if item.get("channel")}),
            "candidate_types": sorted({item["anomaly_type"] for item in items}),
        })
    return result


def _write_anomaly_csv(path: Path, anomalies: list[dict[str, Any]]) -> None:
    fields = ["anomaly_id", "station_id", "channel", "start_utc", "end_utc", "anomaly_type", "original_value", "affected_records", "gps_source_line_references", "observed_offset_seconds", "duration_minutes", "rule_id", "severity", "confidence", "evidence", "action"]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for anomaly in anomalies:
            row = {field: anomaly.get(field) for field in fields}
            row["affected_records"] = json.dumps(anomaly.get("affected_records", []), ensure_ascii=False)
            row["gps_source_line_references"] = json.dumps(anomaly.get("gps_source_line_references", []), ensure_ascii=False)
            row["evidence"] = json.dumps(anomaly.get("evidence", {}), ensure_ascii=False, sort_keys=True)
            writer.writerow(row)


def run_checker_with_rules(data_pack: Path, output_dir: Path, rules_path: Path) -> dict[str, Any]:
    try:
        rules = json.loads(rules_path.read_text(encoding="utf-8"))
        validate_rules(rules)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"invalid rules configuration {rules_path}: {exc}") from exc
    loaded_dir = output_dir / "loaded_json"
    loader_manifest = load_data_pack(data_pack, loaded_dir)
    loaded_stations = _load_station_json(loaded_dir, loader_manifest.get("stations", []))
    normalized = {"manifest": loader_manifest, "stations": [normalize_station(station) for station in loaded_stations]}
    validated = validate_pack(normalized, rules)

    all_anomalies = list(validated["anomalies"])
    provisional_candidates: list[dict[str, Any]] = []
    gps_alignment_proposals: dict[str, list[dict[str, Any]]] = {}
    physical_results: dict[str, dict[str, Any]] = {}
    for station in validated["stations"]:
        physical = validate_station_physical(station, rules, station.get("structural_anomalies", []))
        gps_result = validate_gps_station(station, rules)
        gps_alignment_proposals[station["station_id"]] = gps_result["proposed_timestamp_alignment"]
        peer_stations = [peer for peer in validated["stations"] if peer.get("station_id") != station.get("station_id")]
        temporal_result = detect_station_anomalies_detailed(station, rules, physical["ineligible_cells"], station.get("structural_anomalies", []), peer_stations)
        temporal = temporal_result["confirmed"]
        provisional_candidates.extend(temporal_result["provisional"])
        physical_results[station["station_id"]] = physical
        station["physical_validation"] = {"pressure_validation": physical["pressure_validation"], "ineligible_cells": physical["ineligible_cells"]}
        station["physical_anomalies"] = physical["anomalies"]
        station["temporal_anomalies"] = temporal
        station["provisional_candidates"] = temporal_result["provisional"]
        station["gps_validation"] = {"parsed_records": gps_result["parsed_records"], "alignment_status": gps_result["alignment_status"], "proposed_timestamp_alignment": gps_result["proposed_timestamp_alignment"]}
        all_anomalies.extend(physical["anomalies"])
        all_anomalies.extend(temporal)
        all_anomalies.extend(gps_result["anomalies"])

    # Loader issues are retained in the central anomaly collection so a
    # missing/unreadable source is not lost between phases.
    for loader_issue in loader_manifest.get("issues", []):
        all_anomalies.append({
            "station_id": loader_issue.get("station_id"),
            "channel": None,
            "start_utc": None,
            "end_utc": None,
            "anomaly_type": "loader_issue",
            "original_value": None,
            "affected_row_references": [loader_issue.get("source_row_number")] if loader_issue.get("source_row_number") else [],
            "affected_observations": 1,
            "rule_id": "STRUCT-LOADER",
            "evidence": loader_issue,
            "decision_status": "pending",
        })

    all_anomalies = _standardize_anomalies(all_anomalies, "ANOM")
    provisional_candidates = _standardize_anomalies(provisional_candidates, "CAND")
    gps_anomalies = [item for item in all_anomalies if item.get("anomaly_type", "").startswith("GPS_")]
    anomaly_summaries = _summary_by_station(validated["stations"], all_anomalies)
    provisional_summaries = _provisional_summary_by_station(validated["stations"], provisional_candidates)

    output_dir.mkdir(parents=True, exist_ok=True)
    normalized_dir = output_dir / "normalized"
    normalized_dir.mkdir(parents=True, exist_ok=True)
    for station in validated["stations"]:
        station_output = dict(station)
        station_output.pop("structural_anomalies", None)
        station_output.pop("validation_summary", None)
        (normalized_dir / f"{station['station_id']}.json").write_text(json.dumps(station_output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output_dir / "structural_anomalies.json").write_text(json.dumps({"anomalies": _standardize_anomalies(validated["anomalies"], "STRUCT")}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output_dir / "detected_anomalies.json").write_text(json.dumps({"anomalies": all_anomalies}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    _write_anomaly_csv(output_dir / "detected_anomalies.csv", all_anomalies)
    flag_metadata = {station["station_id"]: station.get("metadata") for station in validated["stations"]}
    flags_summary = generate_flags(output_dir / "detected_anomalies.json", Path.cwd() / "flags.csv", flag_metadata, gps_alignment_proposals, output_dir)
    report_summary = generate_report(data_pack, output_dir, Path.cwd() / "report.html")
    (output_dir / "gps_anomalies.json").write_text(json.dumps({"anomalies": gps_anomalies}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output_dir / "gps_alignment_proposals.json").write_text(json.dumps({"stations": [{"station_id": station["station_id"], "alignment_status": station.get("gps_validation", {}).get("alignment_status"), "proposals": station.get("gps_validation", {}).get("proposed_timestamp_alignment", [])} for station in validated["stations"]]}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output_dir / "provisional_candidates.json").write_text(json.dumps({"candidates": provisional_candidates}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    _write_anomaly_csv(output_dir / "provisional_candidates.csv", provisional_candidates)
    with (output_dir / "anomaly_summary.csv").open("w", encoding="utf-8", newline="") as handle:
        if anomaly_summaries:
            writer = csv.DictWriter(handle, fieldnames=list(anomaly_summaries[0]))
            writer.writeheader()
            writer.writerows(anomaly_summaries)
    (output_dir / "anomaly_summary.json").write_text(json.dumps({"summaries": anomaly_summaries}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output_dir / "provisional_summary.json").write_text(json.dumps({"summaries": provisional_summaries}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with (output_dir / "provisional_summary.csv").open("w", encoding="utf-8", newline="") as handle:
        if provisional_summaries:
            writer = csv.DictWriter(handle, fieldnames=list(provisional_summaries[0]))
            writer.writeheader()
            writer.writerows(provisional_summaries)
    (output_dir / "validation_summaries.json").write_text(json.dumps({"summaries": validated["summaries"]}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output_dir / "validated_stations.json").write_text(json.dumps({"stations": validated["stations"]}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"output_dir": str(output_dir), "stations": len(validated["stations"]), "anomalies": len(all_anomalies), "provisional_candidates": len(provisional_candidates), "flags_summary": flags_summary, "report_summary": report_summary, "summaries": anomaly_summaries}


def main() -> int:
    parser = argparse.ArgumentParser(description="Normalize and structurally validate a weather data pack.")
    parser.add_argument("data_pack", type=Path, help="Path to the data pack folder")
    parser.add_argument("--output-dir", type=Path, help="Output folder (default: <data_pack>/output)")
    parser.add_argument("--rules", type=Path, help="Rules JSON (default: project config/rules.json)")
    args = parser.parse_args()
    data_pack = args.data_pack.expanduser().resolve()
    output_dir = (args.output_dir or data_pack / "output").expanduser().resolve()
    if not data_pack.is_dir():
        print(f"error: data pack folder does not exist: {data_pack}", file=sys.stderr)
        return 2
    try:
        rules_path = (args.rules or Path(__file__).parent / "config" / "rules.json").expanduser().resolve()
        result = run_checker_with_rules(data_pack, output_dir, rules_path)
    except (OSError, ValueError) as exc:
        print(f"error: could not write checker output: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({key: result[key] for key in ("output_dir", "stations", "anomalies", "provisional_candidates", "flags_summary", "report_summary")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

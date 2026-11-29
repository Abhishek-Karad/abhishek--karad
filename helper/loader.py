#!/usr/bin/env python3
"""Load a weather data pack into station-scoped JSON structures.

The loader intentionally keeps source values as strings.  Downstream workers can
perform type conversion/validation without losing the original dataset.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


REQUIRED_METADATA_COLUMNS = {
    "station_id",
    "name",
    "lat",
    "lon",
    "elevation_m",
    "logger_interval_min",
}
REQUIRED_WEATHER_COLUMNS = {
    "timestamp_utc",
    "temp_c",
    "rh_pct",
    "pressure_hpa",
    "wind_kmh",
    "wind_dir_deg",
    "rain_mm",
    "ghi_wm2",
}


def issue(code: str, message: str, *, severity: str = "error", **context: Any) -> dict[str, Any]:
    result = {"code": code, "severity": severity, "message": message}
    result.update({key: value for key, value in context.items() if value is not None})
    return result


def read_text(path: Path, issues: list[dict[str, Any]], **context: Any) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        issues.append(issue("missing_file", f"Required file does not exist: {path}", path=str(path), **context))
    except (OSError, UnicodeError) as exc:
        issues.append(issue("unreadable_file", f"Could not read {path}: {exc}", path=str(path), **context))
    return None


def read_csv_rows(path: Path, issues: list[dict[str, Any]], **context: Any) -> tuple[list[str], list[dict[str, Any]]]:
    text = read_text(path, issues, **context)
    if text is None:
        return [], []
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        headers = reader.fieldnames or []
        rows: list[dict[str, Any]] = []
        for source_row_number, row in enumerate(reader, start=2):
            if None in row:
                issues.append(issue(
                    "schema_inconsistency",
                    "CSV row contains more fields than the header",
                    path=str(path), source_row_number=source_row_number, **context,
                ))
            missing_values = [column for column in headers if row.get(column) is None]
            if missing_values:
                issues.append(issue(
                    "schema_inconsistency",
                    f"CSV row is missing values for columns: {', '.join(missing_values)}",
                    path=str(path), source_row_number=source_row_number,
                    missing_columns=missing_values, **context,
                ))
            # Keep DictReader's raw values and add source location without changing them.
            rows.append({
                "source_row_number": source_row_number,
                "record_order": len(rows) + 1,
                "values": dict(row),
            })
        return headers, rows
    except (csv.Error, UnicodeError) as exc:
        issues.append(issue("unreadable_file", f"Could not parse CSV {path}: {exc}", path=str(path), **context))
        return [], []


def check_columns(headers: Iterable[str], required: set[str], *, file_path: Path, issues: list[dict[str, Any]], station_id: str | None = None) -> None:
    missing = sorted(required - set(headers))
    if missing:
        issues.append(issue(
            "schema_inconsistency",
            f"Missing required columns in {file_path.name}: {', '.join(missing)}",
            path=str(file_path), station_id=station_id, missing_columns=missing,
        ))


def parse_gps(path: Path, station_id: str, issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    text = read_text(path, issues, station_id=station_id)
    if text is None:
        return []
    records = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue
        timestamp, separator, sentence = line.partition(",")
        if not separator or not timestamp.strip() or not sentence.strip():
            issues.append(issue(
                "schema_inconsistency",
                "GPS line must contain a timestamp and NMEA sentence separated by a comma",
                path=str(path), station_id=station_id, source_line_number=line_number,
            ))
        records.append({
            "source_line_number": line_number,
            "record_order": len(records) + 1,
            "raw_line": line,
            "logger_timestamp": timestamp.strip() if separator else None,
            "nmea_sentence": sentence if separator else line,
        })
    return records


def parse_maintenance(path: Path, station_ids: set[str], issues: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    text = read_text(path, issues)
    result = {station_id: [] for station_id in station_ids}
    if text is None:
        return result

    pattern = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\s+(\S+)\s+(.*?)\s*$")
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        match = pattern.match(raw_line)
        if not match:
            issues.append(issue(
                "schema_inconsistency",
                "Maintenance line does not match '<date> <station_id> <note>'",
                path=str(path), source_line_number=line_number,
            ))
            continue
        maintenance_date, station_id, note = match.groups()
        record = {
            "source_line_number": line_number,
            "record_order": len(result.setdefault(station_id, [])) + 1,
            "raw_line": raw_line,
            "date": maintenance_date,
            "station_id": station_id,
            "note": note,
        }
        result[station_id].append(record)
        if station_id not in station_ids:
            issues.append(issue(
                "unknown_station",
                f"Maintenance entry references undiscovered station {station_id}",
                path=str(path), station_id=station_id, source_line_number=line_number,
                severity="warning",
            ))
    return result


def load_data_pack(data_pack: Path, output_dir: Path) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    data_dir = data_pack / "data"
    gps_dir = data_pack / "gps"
    metadata_path = data_pack / "stations.csv"
    maintenance_path = data_pack / "maintenance_log.md"

    metadata_headers, metadata_rows = read_csv_rows(metadata_path, issues)
    check_columns(metadata_headers, REQUIRED_METADATA_COLUMNS, file_path=metadata_path, issues=issues)
    metadata: dict[str, dict[str, Any]] = {}
    for row in metadata_rows:
        values = row["values"]
        station_id = (values.get("station_id") or "").strip()
        if not station_id:
            issues.append(issue("schema_inconsistency", "Metadata row has an empty station_id", path=str(metadata_path), source_row_number=row["source_row_number"]))
            continue
        if station_id in metadata:
            issues.append(issue("schema_inconsistency", f"Duplicate station_id in metadata: {station_id}", path=str(metadata_path), station_id=station_id, source_row_number=row["source_row_number"]))
        metadata[station_id] = {
            "source_row_number": row["source_row_number"],
            "station_id": station_id,
            "name": values.get("name"),
            "latitude": values.get("lat"),
            "longitude": values.get("lon"),
            "elevation": values.get("elevation_m"),
            "logging_interval": values.get("logger_interval_min"),
            "installed": values.get("installed"),
            "values": values,
        }

    weather_files = sorted(data_dir.glob("*.csv")) if data_dir.is_dir() else []
    if not data_dir.exists():
        issues.append(issue("missing_file", f"Required data directory does not exist: {data_dir}", path=str(data_dir)))
    gps_files = sorted(gps_dir.glob("*.nmea")) if gps_dir.is_dir() else []
    station_ids = set(metadata) | {path.stem for path in weather_files} | {path.stem for path in gps_files}
    maintenance = parse_maintenance(maintenance_path, station_ids, issues)

    stations: list[dict[str, Any]] = []
    for station_id in sorted(station_ids):
        station_issues: list[dict[str, Any]] = []
        metadata_record = metadata.get(station_id)
        if metadata_record is None:
            station_issues.append(issue("missing_metadata", f"No stations.csv metadata row for {station_id}", station_id=station_id))

        weather_path = data_dir / f"{station_id}.csv"
        weather_headers, weather_rows = read_csv_rows(weather_path, station_issues, station_id=station_id)
        check_columns(weather_headers, REQUIRED_WEATHER_COLUMNS, file_path=weather_path, issues=station_issues, station_id=station_id)

        gps_path = gps_dir / f"{station_id}.nmea"
        gps_records = parse_gps(gps_path, station_id, station_issues)
        station = {
            "station_id": station_id,
            "metadata": metadata_record,
            "raw_weather_dataset": {
                "source_file": str(weather_path),
                "columns": weather_headers,
                "records": weather_rows,
            },
            "gps_records": {
                "source_file": str(gps_path),
                "records": gps_records,
            },
            "maintenance_information": maintenance.get(station_id, []),
            "issues": station_issues,
        }
        stations.append(station)
        issues.extend(station_issues)

    manifest = {
        "loader": "weather_monitoring_loader",
        "loader_version": "1.0",
        "loaded_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "data_pack": str(data_pack),
        "station_count": len(stations),
        "stations": [station["station_id"] for station in stations],
        "issues": issues,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    for station in stations:
        (output_dir / f"{station['station_id']}.json").write_text(json.dumps(station, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Load a weather data pack into station-scoped JSON files.")
    parser.add_argument("data_pack", type=Path, help="Path to the data pack folder")
    parser.add_argument("--output-dir", type=Path, help="Output folder (default: <data_pack>/loaded_json)")
    args = parser.parse_args()
    data_pack = args.data_pack.expanduser().resolve()
    output_dir = (args.output_dir or data_pack / "loaded_json").expanduser().resolve()
    if not data_pack.is_dir():
        print(f"error: data pack folder does not exist: {data_pack}", file=sys.stderr)
        return 2
    try:
        manifest = load_data_pack(data_pack, output_dir)
    except OSError as exc:
        print(f"error: could not write loader output: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"output_dir": str(output_dir), "station_count": manifest["station_count"], "issue_count": len(manifest["issues"])}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

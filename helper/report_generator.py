"""Generate the printable weather network health report.

The report is deliberately downstream-only.  It reads the existing weather
files and checker outputs, aggregates their evidence, and writes HTML without
performing anomaly detection or modifying the anomaly registry.
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta
from html import escape
import json
from pathlib import Path
import re
from typing import Any


PARAMETERS = [
    ("temp_c", "Temperature"),
    ("rh_pct", "Relative humidity"),
    ("pressure_hpa", "Atmospheric pressure"),
    ("wind_kmh", "Wind speed"),
    ("wind_dir_deg", "Wind direction"),
    ("rain_mm", "Rainfall"),
    ("ghi_wm2", "Solar irradiance"),
]
PARAMETER_NAMES = dict(PARAMETERS)
SENSOR_TYPES = {"PHYSICAL_RANGE_VIOLATION", "SPIKE", "FLATLINE", "SUSPICIOUS_RANGE", "NORMALIZATION_ISSUE", "RAINFALL_SEQUENCE"}
CONFIRMED_SENSOR_TYPES = {"PHYSICAL_RANGE_VIOLATION", "SPIKE", "FLATLINE"}
GPS_TYPES = {"GPS_FIX_FAILURE", "GPS_CHECKSUM_FAILURE", "GPS_MALFORMED_RECORD", "GPS_COORDINATE_INVALID", "GPS_LOCATION_INCONSISTENCY", "GPS_CLOCK_OFFSET", "GPS_CLOCK_OFFSET_TRANSIENT"}
TIME_TYPES = {"BACKWARD_TIMESTAMP", "IRREGULAR_LOGGING_INTERVAL", "TIMESTAMP_GRID_MISMATCH", "MISSING_INTERVAL"}


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(str(value), fmt)
        except (TypeError, ValueError):
            continue
    return None


def _fmt_time(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else "unknown"


def _read_stations(data_pack: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    with (data_pack / "stations.csv").open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            result[row["station_id"]] = row
    return result


def _read_weather(data_pack: Path, station_ids: list[str]) -> tuple[dict[str, list[dict[str, Any]]], list[datetime]]:
    records: dict[str, list[dict[str, Any]]] = {}
    timestamps: list[datetime] = []
    for station_id in station_ids:
        path = data_pack / "data" / f"{station_id}.csv"
        rows: list[dict[str, Any]] = []
        try:
            with path.open(encoding="utf-8", newline="") as handle:
                for row_number, row in enumerate(csv.DictReader(handle), start=2):
                    parsed = _parse_time(row.get("timestamp_utc"))
                    row["_source_row_number"] = row_number
                    row["_parsed_timestamp"] = parsed
                    rows.append(row)
                    if parsed:
                        timestamps.append(parsed)
        except OSError:
            pass
        records[station_id] = rows
    return records, timestamps


def _load_flags(root: Path) -> list[dict[str, Any]]:
    try:
        with (root / "flags.csv").open(encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))
    except OSError:
        return []


def _load_anomalies(output_dir: Path) -> list[dict[str, Any]]:
    data = _read_json(output_dir / "detected_anomalies.json", {})
    return data.get("anomalies", []) if isinstance(data, dict) else []


def _load_audit(root: Path, anomalies: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[int, list[str]]]:
    data = _read_json(root / "flags_audit.json", {})
    by_id = {item.get("anomaly_id"): item for item in data.get("records", []) if item.get("anomaly_id")}
    ids_by_flag: dict[int, list[str]] = {}
    for item in data.get("records", []):
        if item.get("status") == "flag" and item.get("flag_index") is not None:
            ids_by_flag.setdefault(int(item["flag_index"]), []).append(item["anomaly_id"])
    for index, anomaly in enumerate(anomalies, start=1):
        by_id.setdefault(anomaly.get("anomaly_id"), {"anomaly_id": anomaly.get("anomaly_id"), "status": "unmapped"})
    return by_id, ids_by_flag


def _maintenance(data_pack: Path) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    try:
        text = (data_pack / "maintenance_log.md").read_text(encoding="utf-8")
    except OSError:
        return result
    for line in text.splitlines():
        match = re.match(r"^\s*\d{4}-\d{2}-\d{2}\s+(S\w+)\s+(.*)$", line)
        if match:
            result.setdefault(match.group(1), []).append(match.group(2).strip())
    return result


def _source_anomalies(anomalies: list[dict[str, Any]], audit: dict[str, dict[str, Any]], station_id: str) -> list[dict[str, Any]]:
    result = []
    for anomaly in anomalies:
        if anomaly.get("station_id") != station_id:
            continue
        item = dict(anomaly)
        item["audit"] = audit.get(anomaly.get("anomaly_id"), {})
        result.append(item)
    return result


def _flag_action(anomaly: dict[str, Any], flags: list[dict[str, Any]], audit: dict[str, dict[str, Any]]) -> str | None:
    record = audit.get(anomaly.get("anomaly_id"), {})
    if record.get("status") != "flag" or record.get("flag_index") is None:
        return None
    index = int(record["flag_index"]) - 1
    return flags[index].get("action") if 0 <= index < len(flags) else None


def _channel_for_anomaly(anomaly: dict[str, Any]) -> str | None:
    channel = anomaly.get("channel")
    return channel if channel in PARAMETER_NAMES else None


def _classification(station_anomalies: list[dict[str, Any]], parameter: str, flags: list[dict[str, Any]], audit: dict[str, dict[str, Any]], maintenance_notes: list[str] | None = None) -> tuple[str, str]:
    relevant = [item for item in station_anomalies if _channel_for_anomaly(item) == parameter]
    red = []
    yellow = []
    for item in relevant:
        kind = item.get("anomaly_type")
        action = _flag_action(item, flags, audit)
        if kind in CONFIRMED_SENSOR_TYPES and action == "exclude":
            red.append(kind)
        elif kind in SENSOR_TYPES or action == "keep" or audit.get(item.get("anomaly_id"), {}).get("status") == "review":
            yellow.append(kind or "unresolved")
    maintenance_text = " ".join(maintenance_notes or []).lower()
    maintenance_terms = {
        "temp_c": ("temperature",),
        "rh_pct": ("humidity",),
        "pressure_hpa": ("pressure",),
        "wind_kmh": ("anemometer", "wind"),
        "wind_dir_deg": ("anemometer", "wind"),
        "rain_mm": ("rain gauge", "rainfall"),
        "ghi_wm2": ("solar panel", "radiation shield", "irradiance"),
    }
    if any(term in maintenance_text for term in maintenance_terms.get(parameter, ())):
        yellow.append("maintenance context")
    if red:
        return "red", "Confirmed quality problem"
    if yellow:
        return "yellow", "Caution or unresolved finding"
    return "green", "No identified quality concern"


def _expected_grid(start: datetime | None, end: datetime | None, interval_minutes: float) -> int:
    if not start or not end or end < start or interval_minutes <= 0:
        return 0
    return int((end - start).total_seconds() // (interval_minutes * 60)) + 1


def _station_metrics(station_id: str, rows: list[dict[str, Any]], global_start: datetime | None, global_end: datetime | None, interval: float, station_anomalies: list[dict[str, Any]]) -> dict[str, Any]:
    unique = {row["_parsed_timestamp"] for row in rows if row.get("_parsed_timestamp")}
    expected = _expected_grid(global_start, global_end, interval)
    missing = sum(int((item.get("evidence") or {}).get("missing_observations", 0) or 0) for item in station_anomalies if item.get("anomaly_type") == "MISSING_INTERVAL")
    duplicate_extra = sum(int((item.get("evidence") or {}).get("extra_duplicate_rows", 0) or 0) for item in station_anomalies if item.get("anomaly_type") == "DUPLICATE_IDENTICAL")
    completeness = (len(unique) / expected * 100.0) if expected else 0.0
    return {"received": len(rows), "unique": len(unique), "expected": expected, "completeness": completeness, "missing": missing, "duplicate_extra": duplicate_extra}


def _station_recommendation(station_id: str, station_anomalies: list[dict[str, Any]], flags: list[dict[str, Any]], audit: dict[str, dict[str, Any]], maintenance: dict[str, list[str]]) -> dict[str, Any]:
    weights = {"GPS_CLOCK_OFFSET": 100, "FLATLINE": 85, "PHYSICAL_RANGE_VIOLATION": 70, "DUPLICATE_CONFLICTING": 65, "GPS_LOCATION_INCONSISTENCY": 60, "MISSING_INTERVAL": 55, "NORMALIZATION_ISSUE": 50, "SPIKE": 40, "SUSPICIOUS_RANGE": 30, "GPS_FIX_FAILURE": 5, "GPS_CHECKSUM_FAILURE": 5}
    score = 0.0
    for item in station_anomalies:
        kind = item.get("anomaly_type", "")
        action = _flag_action(item, flags, audit)
        rows = len(set(item.get("affected_records", []) or []))
        duration = float(item.get("duration_minutes") or 0)
        multiplier = 1.0 if action in {"exclude", "keep"} else 1.15
        score += weights.get(kind, 10) * multiplier + min(rows, 500) / 25.0 + min(duration, 1440) / 240.0
    unresolved = sum(1 for item in station_anomalies if audit.get(item.get("anomaly_id"), {}).get("status") == "review")
    score += unresolved * 18
    return {"score": score, "unresolved": unresolved, "maintenance": maintenance.get(station_id, [])}


def _main_concern(station_anomalies: list[dict[str, Any]], flags: list[dict[str, Any]], audit: dict[str, dict[str, Any]]) -> str:
    priority = ["GPS_CLOCK_OFFSET", "FLATLINE", "DUPLICATE_CONFLICTING", "PHYSICAL_RANGE_VIOLATION", "GPS_LOCATION_INCONSISTENCY", "MISSING_INTERVAL", "SPIKE", "SUSPICIOUS_RANGE", "GPS_FIX_FAILURE"]
    kinds = {item.get("anomaly_type") for item in station_anomalies}
    for kind in priority:
        if kind in kinds:
            return {
                "GPS_CLOCK_OFFSET": "Persistent GPS-backed clock shift",
                "FLATLINE": "Confirmed sensor flatline",
                "DUPLICATE_CONFLICTING": "Conflicting duplicate records",
                "PHYSICAL_RANGE_VIOLATION": "Physically invalid sensor values",
                "GPS_LOCATION_INCONSISTENCY": "GPS location mismatch",
                "MISSING_INTERVAL": "Missing reporting interval",
                "SPIKE": "Excluded sensor spikes",
                "SUSPICIOUS_RANGE": "Provisional range concern",
                "GPS_FIX_FAILURE": "GPS fix failures",
            }[kind]
    return "No significant identified concern"


def _eligibility(station_anomalies: list[dict[str, Any]], metrics: dict[str, Any], flags: list[dict[str, Any]], audit: dict[str, dict[str, Any]]) -> tuple[str, str]:
    hold_types = {"GPS_CLOCK_OFFSET", "DUPLICATE_CONFLICTING", "MISSING_INTERVAL", "GPS_LOCATION_INCONSISTENCY"}
    hold = [item for item in station_anomalies if item.get("anomaly_type") in hold_types and (_flag_action(item, flags, audit) in {"keep", None} or audit.get(item.get("anomaly_id"), {}).get("status") == "review")]
    selective = [item for item in station_anomalies if item.get("anomaly_type") in SENSOR_TYPES or item.get("anomaly_type", "").startswith("GPS_")]
    if hold:
        restrictions = "Hold affected periods or channels; retain unaffected channels and reliable time periods."
        if any(item.get("anomaly_type") == "GPS_CLOCK_OFFSET" for item in hold):
            restrictions = "Hold the clock-affected segment until timestamp alignment is verified; use unaffected periods selectively."
        return "Hold affected data", restrictions
    if selective:
        return "Include selectively", "Exclude only flagged sensor cells or redundant records; retain unaffected channels and periods."
    return "Include", "No additional restriction identified from the available findings."


def _html_table(headers: list[str], rows: list[list[str]], classes: list[str] | None = None) -> str:
    header_html = "".join(f"<th>{escape(str(header))}</th>" for header in headers)
    body = []
    for row in rows:
        cells = "".join(f"<td>{cell}</td>" for cell in row)
        body.append(f"<tr>{cells}</tr>")
    return f"<table class='{escape(' '.join(classes or []))}'><thead><tr>{header_html}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def _pdf_escape(value: Any) -> str:
    text = str(value).replace("–", "-").replace("—", "-").replace("✓", "OK").replace("✕", "X").replace("!", "!")
    text = text.encode("latin-1", "replace").decode("latin-1")
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class _PdfPage:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.y = 808.0

    def text(self, value: Any, x: float, size: float = 8.0, color: tuple[float, float, float] = (0.15, 0.2, 0.25), bold: bool = False) -> None:
        font = "F2" if bold else "F1"
        self.commands.append(f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg BT /{font} {size:.1f} Tf {x:.1f} {self.y:.1f} Td ({_pdf_escape(value)}) Tj ET")

    def line(self, x1: float, x2: float, color: tuple[float, float, float] = (0.09, 0.23, 0.36), width: float = 1.0) -> None:
        self.commands.append(f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG {width:.1f} w {x1:.1f} {self.y:.1f} m {x2:.1f} {self.y:.1f} l S")

    def rect(self, x: float, y: float, width: float, height: float, fill: tuple[float, float, float], stroke: tuple[float, float, float] = (0.75, 0.8, 0.84)) -> None:
        self.commands.append(f"{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg {stroke[0]:.3f} {stroke[1]:.3f} {stroke[2]:.3f} RG {x:.1f} {y:.1f} {width:.1f} {height:.1f} re B")


def _pdf_table(page: _PdfPage, headers: list[str], rows: list[list[str]], widths: list[float], start_x: float = 32.0, row_height: float = 22.0, font_size: float = 6.8, header_height: float | None = None, status_rows: list[list[str]] | None = None) -> None:
    header_height = header_height or row_height
    x = start_x
    top = page.y
    for width, header in zip(widths, headers):
        page.rect(x, top - header_height, width, header_height, (0.91, 0.94, 0.96))
        page.y = top - header_height + 7
        page.text(header, x + 3, font_size, (0.09, 0.23, 0.36), True)
        x += width
    page.y = top - header_height
    for row_index, row in enumerate(rows):
        x = start_x
        row_top = page.y
        for col_index, value in enumerate(row):
            width = widths[col_index]
            fill = (1.0, 1.0, 1.0)
            if status_rows and row_index < len(status_rows) and col_index > 0:
                fill = {"green": (0.86, 0.94, 0.88), "yellow": (1.0, 0.95, 0.78), "red": (0.97, 0.87, 0.87)}.get(status_rows[row_index][col_index - 1], fill)
            page.rect(x, row_top - row_height, width, row_height, fill)
            page.y = row_top - row_height + (row_height - font_size) / 2 + 1
            page.text(value, x + 3, font_size, (0.15, 0.2, 0.25), col_index == 0)
            x += width
        page.y = row_top - row_height


def _pdf_station_label(station_id: str, name: str) -> str:
    label = f"{station_id} {name}".strip()
    return label if len(label) <= 24 else label[:22].rstrip() + "..."


def _write_pdf(path: Path, period: str, station_data: dict[str, dict[str, Any]], flags: list[dict[str, Any]], review: list[dict[str, Any]], metrics_rows: list[list[str]], primary_id: str | None, secondary_id: str | None, primary_name: str, secondary_name: str, significant: list[dict[str, Any]], maintenance_text: list[str], anomalies: list[dict[str, Any]], audit: dict[str, dict[str, Any]]) -> None:
    """Write a compact A4 PDF using only the Python standard library."""
    pages: list[_PdfPage] = []

    def new_page() -> _PdfPage:
        page = _PdfPage()
        pages.append(page)
        return page

    page = new_page()
    page.text("Weather Network Health Report", 32, 18, (0.07, 0.15, 0.23), True)
    page.y -= 17
    page.text(f"Monitoring period: {period}   |   {len(station_data)} stations monitored", 32, 8, (0.32, 0.39, 0.45))
    page.y -= 16
    page.text("Existing validation and flagging results are summarized here; no corrections are applied.", 32, 7.2, (0.25, 0.3, 0.35))
    page.y -= 14
    page.line(32, 563, width=2)
    page.y -= 17
    page.text("1 - Sensor Parameter Performance", 32, 11, (0.09, 0.23, 0.36), True)
    page.y -= 15
    headers = ["Station"] + [name for _, name in PARAMETERS]
    matrix_rows = []
    matrix_status = []
    for station_id, data in station_data.items():
        matrix_rows.append([_pdf_station_label(station_id, data['metadata'].get('name', ''))])
        statuses = []
        for parameter, name in PARAMETERS:
            status, _ = _classification(data["anomalies"], parameter, flags, audit, data.get("maintenance", []))
            statuses.append(status)
            matrix_rows[-1].append({"green": "OK Green", "yellow": "! Yellow", "red": "X Red"}[status])
        matrix_status.append(statuses)
    _pdf_table(page, headers, matrix_rows, [82] + [68.7] * 7, row_height=22, font_size=6.2, status_rows=matrix_status)
    page.y -= 14
    page.text("GPS, timestamp and station-wide completeness findings remain separate from sensor colours.", 32, 6.8, (0.35, 0.4, 0.45))
    page.y -= 18
    page.text("2 - Spring Climate Summary Eligibility", 32, 11, (0.09, 0.23, 0.36), True)
    page.y -= 15
    eligibility_rows = []
    for station_id, data in station_data.items():
        category, restriction = _eligibility(data["anomalies"], data["metrics"], flags, audit)
        compact_restriction = "Hold affected periods; use unaffected periods." if category == "Hold affected data" else "Exclude flagged cells; retain unaffected data."
        eligibility_rows.append([_pdf_station_label(station_id, data['metadata'].get('name', '')), f"{data['metrics']['completeness']:.1f}%", _main_concern(data["anomalies"], flags, audit), category, compact_restriction])
    _pdf_table(page, ["Station", "Complete", "Main concern", "Recommendation", "Restrictions"], eligibility_rows, [92, 45, 105, 82, 206], row_height=25, font_size=6.1, header_height=23)

    page = new_page()
    page.text("Weather Network Health Report", 32, 14, (0.07, 0.15, 0.23), True)
    page.y -= 18
    page.text("3 - Recommended Technician Visit", 32, 11, (0.09, 0.23, 0.36), True)
    page.y -= 16
    page.rect(32, page.y - 108, 531, 108, (0.97, 0.98, 0.98), (0.72, 0.55, 0.15))
    page.y -= 16
    page.text(f"Priority visit: {primary_id or 'Not available'} - {primary_name}", 42, 10, (0.09, 0.23, 0.36), True)
    page.y -= 14
    page.text("Evidence-weighted priority considers severity, persistence, affected observations and unresolved status.", 42, 7, (0.22, 0.28, 0.33))
    page.y -= 15
    page.text("Key findings:", 42, 7.5, (0.09, 0.23, 0.36), True)
    page.y -= 12
    for item in significant[:3]:
        kind = item.get("anomaly_type", "finding").replace("_", " ").lower().capitalize()
        count = len(set(item.get("affected_records", []) or []))
        duration = item.get("duration_minutes")
        detail = f"{count} affected observations" if count else "event-level evidence"
        if duration:
            detail += f", {duration:g} minutes"
        page.text(f"- {kind}: {detail}.", 48, 7)
        page.y -= 11
    for note in maintenance_text[-1:]:
        page.text(f"- Maintenance context: {note}", 48, 7)
        page.y -= 11
    page.y -= 14
    page.text("One-hour inspection plan", 32, 9, (0.09, 0.23, 0.36), True)
    page.y -= 13
    plan = ["Check logger clock against reliable UTC and record displayed time.", "Inspect power, communications and restart history.", "Inspect affected sensor, cabling, mounting and calibration.", "Record serial numbers and before/after readings without altering history.", "Confirm separation of affected and reliable historical periods."]
    for index, item in enumerate(plan, start=1):
        page.text(f"{index}. {item}", 40, 7)
        page.y -= 11
    page.y -= 7
    page.text(f"Second priority: {secondary_id or 'Not available'} - {secondary_name}.", 32, 7.2, (0.25, 0.3, 0.35), True)
    page.y -= 21
    page.text("4 - Key Network Metrics", 32, 11, (0.09, 0.23, 0.36), True)
    page.y -= 15
    _pdf_table(page, ["Metric", "Value", "Interpretation"], metrics_rows, [190, 75, 266], row_height=21, font_size=7, header_height=22)
    page.y -= 13
    page.text(f"Unresolved findings retained for review: {len(review)}. Keep actions retain original data without modification.", 32, 6.8, (0.35, 0.4, 0.45))

    objects: list[bytes] = []
    def add_object(value: bytes) -> int:
        objects.append(value)
        return len(objects)
    catalog_id = add_object(b"<< /Type /Catalog /Pages 2 0 R >>")
    pages_id = add_object(b"")
    font_regular = add_object(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font_bold = add_object(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    page_ids = []
    content_ids = []
    for pdf_page in pages:
        stream = "1 0 0 1 0 0 cm\n" + "\n".join(pdf_page.commands) + "\n"
        content_id = add_object(f"<< /Length {len(stream.encode('latin-1'))} >>\nstream\n{stream}endstream".encode("latin-1"))
        page_id = add_object(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 {font_regular} 0 R /F2 {font_bold} 0 R >> >> /Contents {content_id} 0 R >>".encode("latin-1"))
        page_ids.append(page_id)
        content_ids.append(content_id)
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("latin-1")
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode("ascii"))
        output.extend(obj)
        output.extend(b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(output)


def generate_report(data_pack: str | Path, output_dir: str | Path, report_file: str | Path = "report.html") -> dict[str, Any]:
    data_pack = Path(data_pack)
    output_dir = Path(output_dir)
    report_file = Path(report_file)
    stations = _read_stations(data_pack)
    station_ids = list(stations)
    weather, all_times = _read_weather(data_pack, station_ids)
    anomalies = _load_anomalies(output_dir)
    flags = _load_flags(report_file.parent)
    artifact_root = output_dir if (output_dir / "flags_audit.json").exists() else report_file.parent
    audit, ids_by_flag = _load_audit(artifact_root, anomalies)
    review = _read_json(artifact_root / "flags_review.json", {}).get("unresolved", [])
    maintenance = _maintenance(data_pack)
    global_start = min(all_times) if all_times else None
    global_end = max(all_times) if all_times else None
    station_data: dict[str, dict[str, Any]] = {}
    for station_id, metadata in stations.items():
        station_anomalies = _source_anomalies(anomalies, audit, station_id)
        interval = float(metadata.get("logger_interval_min") or 10)
        metrics = _station_metrics(station_id, weather.get(station_id, []), global_start, global_end, interval, station_anomalies)
        station_data[station_id] = {"metadata": metadata, "anomalies": station_anomalies, "metrics": metrics, "recommendation": _station_recommendation(station_id, station_anomalies, flags, audit, maintenance), "maintenance": maintenance.get(station_id, [])}

    recommendations = sorted(((station_id, data["recommendation"]) for station_id, data in station_data.items()), key=lambda item: (-item[1]["score"], item[0]))
    primary_id = recommendations[0][0] if recommendations else None
    secondary_id = recommendations[1][0] if len(recommendations) > 1 else None
    primary = station_data.get(primary_id, {}) if primary_id else {}
    primary_anomalies = primary.get("anomalies", [])
    significant = sorted(primary_anomalies, key=lambda item: (-(item.get("duration_minutes") or 0), -(len(set(item.get("affected_records", []) or []))), item.get("anomaly_type", "")))[:5]
    bullets = []
    for item in significant[:3]:
        kind = item.get("anomaly_type", "finding").replace("_", " ").lower()
        count = len(set(item.get("affected_records", []) or []))
        duration = item.get("duration_minutes")
        detail = f"{count} affected observations" if count else "event-level evidence"
        if duration:
            detail += f", {duration:g} minutes"
        bullets.append(f"<li><strong>{escape(kind.capitalize())}:</strong> {escape(detail)}.</li>")
    if not bullets:
        bullets = ["<li>No material issue requiring a technician visit was identified.</li>"]
    maintenance_text = primary.get("recommendation", {}).get("maintenance", [])
    if maintenance_text:
        bullets.append(f"<li><strong>Maintenance context:</strong> {escape(maintenance_text[-1])}</li>")

    matrix_rows = []
    for station_id, data in station_data.items():
        cells = [f"<th scope='row'>{escape(station_id)}<br><span class='muted'>{escape(data['metadata'].get('name', ''))}</span></th>"]
        for parameter, _ in PARAMETERS:
            status, label = _classification(data["anomalies"], parameter, flags, audit, maintenance.get(station_id, []))
            symbol = {"green": "✓", "yellow": "!", "red": "✕"}[status]
            cells.append(f"<td class='status-{status}' title='{escape(label)}'><span class='symbol'>{symbol}</span> {escape(status.title())}</td>")
        matrix_rows.append(cells)
    matrix = "<table class='matrix'><thead><tr><th>Station</th>" + "".join(f"<th>{escape(name)}</th>" for _, name in PARAMETERS) + "</tr></thead><tbody>" + "".join(f"<tr>{''.join(row)}</tr>" for row in matrix_rows) + "</tbody></table>"

    eligibility_rows = []
    for station_id, data in station_data.items():
        category, restriction = _eligibility(data["anomalies"], data["metrics"], flags, audit)
        concern = _main_concern(data["anomalies"], flags, audit)
        eligibility_rows.append([escape(f"{station_id} — {data['metadata'].get('name', '')}"), f"{data['metrics']['completeness']:.1f}%", escape(concern), escape(category), escape(restriction)])
    eligibility = _html_table(["Station and name", "Completeness", "Main quality concern", "Recommendation", "Restrictions"], eligibility_rows, ["eligibility"])

    total_expected = sum(data["metrics"]["expected"] for data in station_data.values())
    total_received = sum(data["metrics"]["received"] for data in station_data.values())
    total_unique = sum(data["metrics"]["unique"] for data in station_data.values())
    missing_total = sum(data["metrics"]["missing"] for data in station_data.values())
    duplicate_total = sum(data["metrics"]["duplicate_extra"] for data in station_data.values())
    sensor_exclusions = set()
    gps_flags = 0
    for index, flag in enumerate(flags, start=1):
        ids = ids_by_flag.get(index, [])
        source = [anomaly for anomaly in anomalies if anomaly.get("anomaly_id") in ids]
        if flag.get("channel") == "metadata":
            gps_flags += 1
        if flag.get("action") == "exclude":
            for anomaly in source:
                channel = _channel_for_anomaly(anomaly)
                if channel:
                    sensor_exclusions.update((anomaly.get("station_id"), row, channel) for row in anomaly.get("affected_records", []) if row is not None)
    metric_rows = [
        ["Stations monitored", str(len(station_ids)), "Independent station records assessed"],
        ["Expected weather observations", f"{total_expected:,}", "Unique expected-grid positions"],
        ["Received weather records", f"{total_received:,}", "Original rows, including duplicates"],
        ["Unique timestamp coverage", f"{total_unique:,}", "Station/timestamp pairs; duplicates not counted as coverage"],
        ["Confirmed missing observations", f"{missing_total:,}", "From existing missing-interval evidence"],
        ["Redundant duplicate observations", f"{duplicate_total:,}", "Identical duplicate rows only"],
        ["Sensor measurements flagged for exclusion", f"{len(sensor_exclusions):,}", "Unique station/row/sensor cells"],
        ["GPS-related failure events", f"{gps_flags:,}", "Consolidated GPS metadata flags"],
        ["Total consolidated problems", f"{len(flags):,}", "Rows in flags.csv"],
        ["Unresolved findings", f"{len(review):,}", "Entries retained in flags_review.json"],
    ]
    metrics = _html_table(["Metric", "Value", "Interpretation"], [[escape(a), escape(b), escape(c)] for a, b, c in metric_rows], ["metrics"])

    period = f"{_fmt_time(global_start)} – {_fmt_time(global_end)}"
    primary_name = primary.get("metadata", {}).get("name", primary_id or "not available")
    secondary_name = station_data.get(secondary_id, {}).get("metadata", {}).get("name", secondary_id or "not available")
    html = f"""<!doctype html>
<html lang='en'><head><meta charset='utf-8'><title>Weather Network Health Report</title>
<style>
@page {{ size: A4 portrait; margin: 12mm 11mm 12mm; }}
* {{ box-sizing:border-box; }} body {{ margin:0; background:#fff; color:#263241; font:9px/1.28 Arial, Helvetica, sans-serif; }}
h1 {{ margin:0; color:#12263a; font-size:20px; letter-spacing:.2px; }} h2 {{ margin:9px 0 4px; padding-bottom:3px; border-bottom:2px solid #173b5c; color:#173b5c; font-size:12px; }}
h3 {{ margin:4px 0 3px; color:#173b5c; font-size:10px; }} p {{ margin:3px 0 5px; }} .header {{ border-bottom:3px solid #173b5c; padding-bottom:7px; margin-bottom:5px; }}
.subtitle {{ color:#526272; margin-top:3px; }} .muted {{ color:#667788; font-size:8px; font-weight:normal; }}
table {{ width:100%; border-collapse:collapse; margin:4px 0 6px; }} th,td {{ border:1px solid #cbd3da; padding:3px 4px; vertical-align:top; }} th {{ background:#eaf0f4; color:#173b5c; font-weight:bold; }}
.matrix {{ table-layout:fixed; font-size:8px; }} .matrix th:first-child {{ width:17%; }} .matrix th {{ text-align:center; }} .matrix td {{ text-align:center; font-weight:bold; }}
.status-green {{ background:#dcefe2; color:#1f6334; }} .status-yellow {{ background:#fff2c7; color:#765900; }} .status-red {{ background:#f8dddd; color:#8b2525; }} .symbol {{ font-size:10px; }}
.legend {{ color:#4d5a66; margin:2px 0 4px; }} .legend span {{ display:inline-block; padding:2px 6px; margin-right:5px; border:1px solid #cbd3da; }}
.eligibility {{ font-size:7.7px; }} .eligibility th:nth-child(1) {{ width:18%; }} .eligibility th:nth-child(2) {{ width:10%; }} .eligibility th:nth-child(3) {{ width:20%; }} .eligibility th:nth-child(4) {{ width:16%; }}
.metrics {{ font-size:8px; }} .metrics th:nth-child(1) {{ width:34%; }} .metrics th:nth-child(2) {{ width:15%; }}
.recommendation {{ border:1px solid #9aaebb; border-left:5px solid #bd7e18; padding:6px 8px; background:#f8fafb; }} ul {{ margin:3px 0 4px 16px; padding:0; }} li {{ margin:2px 0; }} .plan {{ columns:2; column-gap:20px; }}
.footer {{ margin-top:5px; border-top:1px solid #cbd3da; color:#667788; font-size:7.5px; }}
@media print {{ h2 {{ break-after:avoid; }} table, .recommendation {{ break-inside:avoid; }} }}
</style></head><body>
<div class='header'><h1>Weather Network Health Report</h1><div class='subtitle'>Monitoring period: {escape(period)} &nbsp; | &nbsp; {len(station_ids)} stations monitored</div><p>This report summarizes data completeness, sensor reliability and practical maintenance priorities for the spring climate summary. It uses existing validation and flagging results; it does not apply corrections.</p></div>
<h2>1 — Sensor Parameter Performance</h2>
<div class='legend'><span class='status-green'>✓ Green — no identified concern</span><span class='status-yellow'>! Yellow — requires caution</span><span class='status-red'>✕ Red — confirmed or strongly supported problem</span></div>
{matrix}
<p class='muted'>GPS, timestamp and station-wide completeness findings are reported separately and do not automatically change an individual weather sensor's colour.</p>
<h2>2 — Spring Climate Summary Eligibility</h2>
{eligibility}
<h2>3 — Recommended Technician Visit</h2>
<div class='recommendation'><h3>Priority visit: {escape(primary_id or 'Not available')} — {escape(primary_name)}</h3><p>This station has the highest evidence-weighted maintenance priority. The score considers severity, persistence, affected observations, unresolved status and likely impact on recoverable historical data rather than simply counting flags.</p><ul>{''.join(bullets)}</ul><h3>One-hour inspection plan</h3><ol class='plan'><li>Check logger clock against a reliable UTC reference and record the displayed time.</li><li>Inspect power, communications and recent restart history.</li><li>Inspect the affected sensor, cabling, mounting and calibration condition.</li><li>Photograph serial numbers and record before/after readings without altering historical files.</li><li>Confirm whether the affected period can be separated from reliable historical observations.</li></ol><p><strong>Second priority:</strong> {escape(secondary_id or 'Not available')} — {escape(secondary_name)}. It ranks below the selected station under the same evidence-weighted criteria.</p></div>
<h2>4 — Key Network Metrics</h2>
{metrics}
<div class='footer'>Prepared from existing station datasets, anomaly evidence, consolidated flags, audit mappings and maintenance records. “Keep” means retain without modification while preserving the documented uncertainty.</div>
</body></html>"""
    report_file.parent.mkdir(parents=True, exist_ok=True)
    report_file.write_text(html, encoding="utf-8")
    pdf_file = report_file.with_suffix(".pdf")
    _write_pdf(pdf_file, period, station_data, flags, review, metric_rows, primary_id, secondary_id, primary_name, secondary_name, significant, maintenance_text, anomalies, audit)
    return {"report_file": str(report_file), "pdf_file": str(pdf_file), "monitoring_period": period, "primary_station": primary_id, "secondary_station": secondary_id, "stations": len(station_ids), "flags": len(flags), "unresolved": len(review)}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Generate the weather network health report.")
    parser.add_argument("data_pack", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, default=Path("report.html"))
    args = parser.parse_args()
    print(json.dumps(generate_report(args.data_pack, args.output_dir, args.report), indent=2))

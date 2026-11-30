**Name:** Abhishek Karad  
**Email:** abhishekkarad29@gmail.com  
**YouTube Link:** [Demo Video](https://youtu.be/pd-tw3czbqk)  
**Run:** `python3 checker.py ridgeline_data_pack`

# Weather Monitoring and Anomaly Detection Pipeline

This project loads weather-station data packs, preserves the original observations, validates structure and physical plausibility, detects temporal anomalies, validates GPS and logger-clock information, consolidates findings into assignment flags, and produces a network health report.

The pipeline is designed for unseen data packs. Station identifiers, anomaly dates, expected counts, correction values, and output totals are discovered from the input data and configuration rather than hardcoded.

## What the pipeline does

The processing flow is:

1. **Loading** — discovers station weather CSV files, station metadata, GPS NMEA files, and maintenance information.
2. **Normalization** — preserves original values, normalized values, source rows, order, GPS records, maintenance details, metadata, and loader issues.
3. **Structural validation** — checks schemas, timestamps, duplicate records, logging intervals, missing intervals, metadata, and normalization issues.
4. **Physical validation** — checks configured limits for temperature, humidity, station-level pressure, rainfall, wind, wind direction, and solar irradiance.
5. **Temporal anomaly detection** — identifies spikes, flatlines, rainfall sequences, and configured temporal patterns using existing robust statistics.
6. **GPS validation** — parses NMEA data, checks checksums and fixes, validates coordinates, detects persistent location problems, and evaluates logger-clock offsets.
7. **Flag generation** — consolidates existing findings into `flags.csv` without running detection again or modifying measurements.
8. **Reporting** — creates the HTML and PDF network health reports from existing outputs.

Anomaly detection is separate from cleaning. The pipeline does not delete or permanently correct weather measurements.

## Requirements

### Runtime

- Python 3.10 or newer.
- No third-party Python packages are required for normal pipeline execution.
- The PDF report is generated using the Python standard library.

### Optional verification tools

These are not required to run the pipeline, but are useful for inspecting generated PDFs:

- Poppler (`pdfinfo`, `pdftoppm`), or
- `pypdfium2` for rendering PDF pages to images.

If using a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

There is currently no dependency installation step beyond Python itself. If you want optional PDF inspection tools, install them separately in the environment used for inspection.

## Repository layout

```text
weather_anomaly_detection/
├── checker.py                    # Root pipeline entrypoint
├── decisions.md                  # Assignment decisions and interpretation
├── flags.csv                    # Assignment-facing consolidated flags
├── report.html                  # Printable HTML health report
├── report.pdf                   # A4 PDF health report
├── config/
│   └── rules.json                # Reporting period, thresholds, GPS rules
├── helper/                       # Pipeline implementation modules
│   ├── anomaly_detector.py
│   ├── flags_generator.py
│   ├── gps_validator.py
│   ├── loader.py
│   ├── normalizer.py
│   ├── physical_validator.py
│   ├── report_generator.py
│   └── validator.py
├── tests/                        # Unit and integration-oriented tests
└── ridgeline_data_pack/
    ├── stations.csv
    ├── data/                     # Station weather CSV files
    ├── gps/                      # Station NMEA files
    ├── maintenance_log.md
    └── output/                   # Generated pipeline outputs
```

The root directory intentionally contains the main entrypoint and assignment deliverables. Intermediate and detailed generated files belong in the data pack's `output/` directory.

## Input data-pack format

Pass a folder containing the following structure:

```text
data_pack/
├── stations.csv
├── data/
│   ├── S01.csv
│   ├── S02.csv
│   └── ...
├── gps/
│   ├── S01.nmea
│   ├── S02.nmea
│   └── ...
└── maintenance_log.md
```

### `stations.csv`

Required station metadata columns:

```text
station_id,name,lat,lon,elevation_m,installed,logger_interval_min
```

The station IDs are discovered dynamically. The loader does not assume a fixed range such as `S01`–`S08`.

### Weather station CSV files

The expected weather schema is configured and validated. The supplied pack uses:

```text
timestamp_utc,temp_c,rh_pct,pressure_hpa,wind_kmh,wind_dir_deg,rain_mm,ghi_wm2
```

Units are preserved as documented. The normalizer does not silently convert units or discard precision.

### GPS files

GPS files contain logger timestamps and NMEA sentences, including `$GPRMC` and `$GPGGA` records. The GPS validator preserves source line references and does not invalidate weather observations merely because a GPS fix is temporarily unavailable.

## Running the pipeline

From the repository root:

```bash
python3 checker.py ridgeline_data_pack
```

To use a different data pack:

```bash
python3 checker.py /path/to/data_pack --rules config/rules.json
```

To choose a separate generated-output directory:

```bash
python3 checker.py /path/to/data_pack \
  --output-dir /path/to/data_pack/output \
  --rules config/rules.json
```

The checker automatically runs all pipeline phases and regenerates:

- root-level `flags.csv`
- root-level `report.html`
- root-level `report.pdf`
- data-pack `output/` artifacts

## Generated outputs

### Root deliverables

#### `flags.csv`

The assignment-facing seven-column file:

```text
station_id,channel,start_utc,end_utc,issue,action,note
```

Allowed actions are:

- `exclude` — remove only a confirmed unreliable measurement, corrupted GPS sentence, or redundant identical record in downstream processing.
- `correct` — reserved for an existing verified correction proposal with matching affected rows and supporting evidence.
- `keep` — retain the original data without modification while documenting uncertainty or an unresolved concern.

### `output/` artifacts

The output directory contains:

- `loaded_json/` — loader-level station objects and manifest.
- `normalized/` — normalized station objects preserving complete source information.
- `detected_anomalies.json` and `detected_anomalies.csv` — the complete anomaly registry.
- `structural_anomalies.json` — structural validation findings.
- `anomaly_summary.json` and `anomaly_summary.csv` — station-level anomaly summaries.
- `gps_anomalies.json` — GPS-specific anomaly records.
- `gps_alignment_proposals.json` — proposed, non-permanent timestamp alignments.
- `provisional_candidates.json` and `provisional_candidates.csv` — provisional temporal findings.
- `provisional_summary.json` and `provisional_summary.csv` — provisional station summaries.
- `validation_summaries.json` — structural validation summaries.
- `validated_stations.json` — validated station objects.
- `flags_audit.json` — mapping from every input anomaly ID to a flag, review entry, or consolidation status.
- `flags_review.json` — unresolved findings that require human review.
- `flags_summary.json` — flag counts, consolidation accounting, action counts, and station totals.

The audit file is the traceability source. Every original anomaly must be represented by a consolidated flag or an unresolved review entry.

## Understanding the reports

### `report.html` and `report.pdf`

The network health report contains four sections:

1. **Sensor Parameter Performance** — a station-by-parameter matrix using green, yellow, and red classifications.
2. **Spring Climate Summary Eligibility** — station-level completeness and inclusion recommendations.
3. **Recommended Technician Visit** — one prioritized station, the main evidence, a second priority, and a one-hour inspection plan.
4. **Key Network Metrics** — expected observations, received records, unique coverage, missing observations, duplicate rows, excluded sensor cells, GPS events, consolidated problems, and unresolved findings.

The report distinguishes:

- raw weather records from unique timestamp coverage;
- weather sensor cells from GPS sentences;
- missing observations from existing records;
- consolidated anomaly events from individual detector findings;
- confirmed faults from provisional or unresolved concerns.

An individual sensor problem does not automatically make every channel at that station unusable.

## Important interpretation rules

- Original observations and row order are preserved.
- Duplicate records do not increase completeness.
- Identical duplicates can be excluded as redundant; conflicting duplicates remain unresolved until investigated.
- GPS fix failures and location mismatches do not automatically invalidate weather sensor readings.
- Missing intervals are reported, not filled with fabricated observations.
- Suspicious range findings are not automatically treated as physically invalid.
- Clock alignment proposals are not treated as verified corrections unless their status, source-row coverage, offset, and GPS evidence support correction.
- Persistent shift candidates are kept separate from confirmed anomaly statistics when they remain provisional.
- No cleaning or correction is applied during detection or report generation.

## Configuration

Edit `config/rules.json` to change documented rules. The configuration contains:

- reporting period;
- channel-to-parameter mapping;
- physical thresholds;
- spike and flatline settings;
- GPS location and clock tolerances;
- candidate classification and corroboration requirements;
- drift, scaling, and persistent-shift enablement.

Configuration changes should be reviewed carefully because they affect the meaning of downstream flags and reports.

## Testing

Run all tests from the repository root:

```bash
python3 -m unittest discover -s tests -q
```

The tests cover normalization and structural validation, physical validation, temporal anomaly detection, GPS validation, and flag generation.

For a syntax-only check:

```bash
python3 -m py_compile checker.py helper/*.py tests/*.py
```

## Troubleshooting

### `detected_anomalies.json` is missing

Run `checker.py` first. The flag generator and report generator are downstream components and expect the existing pipeline outputs.

### A station does not appear in the output

Check that its weather CSV is present in `data/`, its `station_id` is present in `stations.csv`, and the loader manifest in `output/loaded_json/manifest.json` contains the station.

### A finding is in `flags_review.json`

This means the available evidence did not support an automatic `exclude`, `correct`, or `keep` decision. Review the anomaly evidence, source rows, and GPS references before making a cleaning decision.

### The report recommends a station visit

The recommendation is evidence-weighted. It considers severity, persistence, affected observations, unresolved status, duration, maintenance context, and potential impact on recoverable data rather than simply counting flags.


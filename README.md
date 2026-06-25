# SAT Case Status Scraper

This project contains a Python scraper for collecting case-status metadata from the Securities Appellate Tribunal (SAT) case-status website.

The scraper lives in `sat_scraper.py`. It searches SAT case records by appeal number, opens the detailed case-history modal for each found case, extracts case metadata, and saves the results incrementally to JSON and CSV.

## What It Scrapes

By default, the scraper searches:

- Bench: `1`
- Case type: `SEBI` with SAT case type id `1`
- Years: `2022` through `2025`
- Case numbers: sequentially from `1`, or from the next case number after existing JSON output
- Output folder: `exports`, relative to this project directory

These values are now configurable from the command line. The scraping logic still uses the same SAT endpoints and table parsing flow.

## SAT Endpoints

The scraper uses:

```python
self.base_url = "https://satweb.sat.gov.in/case-status"
self.search_url = "https://satweb.sat.gov.in/get-case-status"
self.history_url = "https://satweb.sat.gov.in/get-case-history"
```

The flow is:

1. Open the case-status page.
2. Read the hidden `security_token`.
3. Search a case by bench, case type, case number, and filing year.
4. Extract the result row.
5. Open the case-history modal using the internal `case_id`.
6. Extract party details and listing-history rows.
7. Save one output record immediately.

## Output Files

Exports are written to:

```text
exports/sat_cases.json
exports/sat_cases.csv
exports/sat_cases_2022.csv
exports/sat_cases_2023.csv
exports/sat_cases_2024.csv
exports/sat_cases_2025.csv
exports/sat_scraper.log
exports/audit_report.csv
exports/audit_report.json
exports/audit_report.md
```

The folder is relative to the current working directory when you run the script. If you run it from this repository, exports are created at:

```text
./exports
```

`sat_cases.csv` is the combined export. The `sat_cases_<year>.csv` files contain the same columns, split by appeal year.

`sat_scraper.log` records scraper progress and errors. The audit reports compare yearly export counts with configured expected counts, summarize per-run search/save activity, and flag shortfalls or surplus rows.

## Output Columns

| Column | Meaning |
|---|---|
| `case_id` | Internal SAT filing/case identifier used to fetch case history |
| `appeal_no` | Appeal number shown on the SAT website |
| `case_type` | Case type label, default `SEBI` |
| `filing_date` | Filing date normalized to `dd-mm-yyyy` |
| `disposal_date` | Latest valid date found in the case listing history, normalized to `dd-mm-yyyy`, for disposed/decided cases |
| `case_status` | Current SAT status |
| `listing_date_count` | Count of valid listing dates found in the case listing-history table |
| `petitioners` | Applicant/petitioner name |
| `respondents` | Respondent name |
| `scraped_on` | Local scrape date normalized to `dd-mm-yyyy` |

Example:

```csv
case_id,appeal_no,case_type,filing_date,disposal_date,case_status,listing_date_count,petitioners,respondents,scraped_on
100010000022025,0005/2025,SEBI,06-01-2025,13-01-2025,Dispose,3,Satish Agarwal HUF,SEBI,23-06-2026
```

## Disposal Date Logic

The SAT case-history modal can show listing dates in a non-chronological order. The scraper therefore no longer uses the first visible listing date as the disposal date.

For disposed or decided cases, it now:

1. Parses every valid date in the case listing-history table.
2. Computes the latest date from the full set.
3. Saves that latest date as `disposal_date`.
4. Saves the number of parsed listing dates as `listing_date_count`.

For example, if a case-history table contains:

```text
25 Jan 2024
30 Mar 2023
24 Jan 2023
05 Jul 2023
12 Jul 2024
```

the exported `disposal_date` will be:

```text
12-07-2024
```

## Date Normalization

Dates extracted from SAT are normalized to:

```text
dd-mm-yyyy
```

Supported input formats include:

- `06 Jan 2025`
- `06 January 2025`
- `06-01-2025`
- `06/01/2025`
- `2025-01-06`

If a date cannot be parsed, the scraper preserves the original text for filing dates and leaves disposal dates blank when no valid listing date is available.

## Worker Settings

The previous direct-run configuration used a hardcoded high worker count. That has been removed.

The script now defaults to:

```text
--workers 8
```

Workers are distributed across year/case-type tasks. For the default four-year SEBI scrape, this means about two worker threads per year. This keeps the scrape concurrent without making the public SAT website carry an unnecessarily aggressive request load.

Lower worker counts do not reduce data quality. They only reduce request concurrency.

## Installation

Install the required packages:

```bash
pip install requests beautifulsoup4
```

The script otherwise uses Python standard-library modules.

## Run

From this repository:

```bash
python3 sat_scraper.py
```

This writes to:

```text
./exports/sat_cases.json
./exports/sat_cases.csv
```

## Useful Commands

Run the default SEBI scrape:

```bash
python3 sat_scraper.py
```

Scrape only 10 disposed/decided SEBI cases from 2025:

```bash
python3 sat_scraper.py --start-year 2025 --end-year 2025 --disposed-only --limit 10 --workers 1
```

Change the relative output directory:

```bash
python3 sat_scraper.py --output exports/test_run
```

Use a different year range:

```bash
python3 sat_scraper.py --start-year 2020 --end-year 2025
```

Use a different case type if the SAT id is known:

```bash
python3 sat_scraper.py --case-type-id 1 --case-type-name SEBI
```

Use a lower request rate:

```bash
python3 sat_scraper.py --workers 4 --request-delay 1.5
```

Create only the audit files from existing exports:

```bash
python3 sat_scraper.py --output exports --audit-only
```

Backfill missing records without rewriting existing rows:

```bash
python3 sat_scraper.py --output exports --start-year 2022 --end-year 2025 --fill-missing
```

Resume a specific skipped scan range:

```bash
python3 sat_scraper.py --output exports --start-year 2022 --end-year 2022 --fill-missing --min-case-by-year 2022=1044 --max-case-by-year 2022=1849
```

## CLI Options

| Option | Default | Meaning |
|---|---:|---|
| `--output` | `exports` | Relative export folder |
| `--start-year` | `2022` | First filing year |
| `--end-year` | `2025` | Last filing year |
| `--workers` | `8` | Overall worker count |
| `--bench` | `1` | SAT bench id |
| `--case-type-id` | `1` | SAT case type id |
| `--case-type-name` | `SEBI` | Case type label in exports |
| `--request-delay` | `1.0` | Delay after each search request |
| `--missing-case-gap` | `100` | Stop a year after this many case numbers beyond the latest found case |
| `--limit` | none | Stop after saving this many records in the current run |
| `--disposed-only` | off | Save only disposed/decided cases |
| `--expected-counts` | `2022=992,2023=726,2024=530,2025=433` | Expected yearly counts for audit status |
| `--audit-only` | off | Write audit reports from existing exports without scraping |
| `--fill-missing` | off | Scan case numbers and append only records whose `case_id` is not already exported |
| `--missing-scan-multiplier` | `4` | Default fill-missing scan ceiling is expected count multiplied by this value |
| `--min-case-by-year` | none | Per-year fill-missing start point, for example `2022=1044,2023=490` |
| `--max-case-by-year` | none | Per-year fill-missing end point, for example `2022=1849` |

## Resume Behavior

If `exports/sat_cases.json` already exists, the scraper loads it and finds the highest scraped appeal number for each year. It then resumes from the next case number.

This resume logic depends on `appeal_no` being in a `number/year` format, such as:

```text
0005/2025
```

If you run a small test with `--limit`, use a separate output folder or delete the test export before running a full scrape.

For interrupted or incomplete exports, use `--fill-missing`. It reloads existing `case_id` values from JSON, scans the requested case-number range, and appends only records that are not already present. Use `--min-case-by-year` and `--max-case-by-year` to resume a known skipped window without repeating the whole year.

## Stop Condition

The scraper does not know the last case number for a year in advance. It stops a year after it has checked more than `--missing-case-gap` case numbers beyond the highest valid case found.

Default:

```text
--missing-case-gap 100
```

This is a heuristic. If SAT case numbering has very large gaps, increase the value.

## Data Quality Notes

- Disposal date is inferred from SAT case listing history, not from a dedicated disposal-date field.
- The latest valid listing date is used because SAT history rows may not be chronologically sorted.
- `listing_date_count` helps verify how much listing-history evidence was available for a case.
- Party names are first read from search results, then improved from the case-history modal when available.
- The listing-history rows themselves are parsed internally but are not exported as a separate history file yet.
- CSV and JSON are saved incrementally after each case, so partial progress survives interruption.
- Duplicate protection is by SAT `case_id`; fill-missing skips already exported cases before opening case history.
- Audit files can be regenerated with `--audit-only` after any scrape or manual inspection.

## Suggested Future Improvements

- Export full listing history to a separate `sat_case_history.csv`.
- Store results in SQLite for safer resume and querying.
- Add automated tests around SAT HTML snippets.
- Add an optional order-PDF downloader.

## Plain-English Summary

The scraper asks the SAT backend:

```text
Does case number X exist for this year and case type?
```

When a case exists, it opens the detail modal, extracts parties and listing history, normalizes date fields, computes the latest listing date for disposed cases, counts listing dates, and writes the result to `./exports`.

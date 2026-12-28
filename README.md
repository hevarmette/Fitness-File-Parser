# Fitness File Parser

This is from a project I did in school, I only maintain .fit file support now.

Parse `.fit` activity files into a PostgreSQL database. Designed for personal fitness data warehousing — extract lap, record, session, and event data from your watch exports and store them in a relational schema for analysis. I have only tested Garmin .fit files. See the FIT SDK from Garmin to see how the file is structured and how to add additional frames/fields for other manufacturers, if the parser does not work.
If you are just holding one persons data, you may consider using a sqlite database instead of PostgreSQL for ease of use.

I connect the database to a [locally hosted website](https://github.com/hevarmette/Activity-Calendar) to display results and analyze activities.

## Features

- Parse `.fit` files from Garmin watches (direct USB export) or Garmin Connect ([bulk export with JSON metadata](https://github.com/petergardfjall/garminexport))
    - Garmin export (the link above) is now deprecated, although it still works for me, so I recommend just exporting from watch to PC or downloading your data from Garmin Connect. I use [Gadgetbridge](https://gadgetbridge.org) to automatically get the .fit files off my watch, but that's another story.
    - **Edit on 10/21/2026**: Garmin has now provided free API access to your personal Garmin Connect data through its [official API](https://developer.garmin.com/gc-developer-program/overview/)
- Automatic activity naming via reverse geocoding (OSM Nominatim)
- Fallback to SQL file output when database is unavailable
- Incremental loading — defaults to processing files newer than the latest activity in the database, with an optional `CHECK_DB_FOR_EXISTING` mode to check whether each activity already exists in the database (`activity.activity_id` for Garmin Connect files, or `file_id` header metadata for watch files)
- Swimming lap counting with active/recovery distinction

## Database Schema

The schema consists of 7 tables with `activity` as the central table:

| Table      | Description                                                              |
| ---------- | ------------------------------------------------------------------------ |
| `activity` | One row per activity — timestamps, name, distance, duration, feel/effort |
| `session`  | Session-level aggregates — sport type, bounds, totals, pool info         |
| `lap`      | Per-lap splits — distance, time, heart rate, running dynamics, power     |
| `record`   | GPS trackpoints — lat/lon, altitude, speed, HR, cadence                  |
| `file_id`  | Device metadata — manufacturer, serial number                            |
| `length`   | Swimming lengths — stroke type, speed, stroke count                      |
| `event`    | Activity events — start, stop, lap triggers                              |

Run `schema_garmin_data.sql` to create the tables. The database must already exist.

## Prerequisites

- Python 3.10+
- PostgreSQL database software
- `.fit` files from a Garmin device (watch export or Garmin Connect bulk export)

## Setup

```bash
git clone https://github.com/your-username/Fitness-File-Parser.git
cd Fitness-File-Parser
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` file in the project root (see `.env.example`):

```env
DATABASE_URL="postgresql://user_name:password@host_name:port/database_name?sslmode=require"
# DB_UI_LOCAL is also supported as a fallback for existing local setups.
SCHEMA=your_schema
FIT_DIR=/path/to/your/fit/files/
```

> **Note:** `FIT_DIR` must end with a trailing slash.

Initialize the database (creates tables, `pg_trgm`, FK indexes, and `calendar_app` / `fit_parser` roles on the active `search_path` schema):

```bash
PGOPTIONS="-c search_path=your_schema,public" psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f schema_garmin_data.sql
```

Or run the migration runner (which applies `migrations/*.sql`, optionally runs `schema_garmin_data.sql` with `--init-schema`, configures read-only comparison schemas, and verifies permissions):

```bash
python3 run_migrations.py --init-schema --schema your_schema
```

## Usage

### Garmin Connect files (`.fit` + `_summary.json`)

For bulk exports from Garmin Connect where each activity has a `.fit` file and a corresponding `_summary.json` file:

```bash
python3 parse_fit_garmin_connect.py -c
```

**Assumptions:**

- Files are named `{timestamp}_{activity_id}.fit` (e.g. `2024-01-15T08.30.00_{id}.fit`)
- A matching `{timestamp}_{activity_id}_summary.json` exists alongside each `.fit` file
- Set `ONLY_WRITE_FILE = True` in the script to generate SQL files without a database connection
- Pass `--check-existing` (or `-c`) to load any file whose `activity_id` does not yet exist in `activity` (instead of inserting activities after a certain date, `after_date`, which is the default):
- Pass `--dry-run` (or `-n`) with or without `-c` to preview which files would be parsed or skipped without writing to the database:
  ```bash
  python3 parse_fit_garmin_connect.py -c -n
  ```
- Pass `--schema <name>` to target a specific PostgreSQL schema without editing `.env`.
- Pass `--verbose` (or `-v`) to enable stage timing logs and hang watchdog diagnostics (`timing.log`).

### Original files (`.fit` only)

For files exported directly from a watch via USB, or files with no summary .json file:

```bash
python3 parse_fit_watch.py -c
```

**Assumptions:**

- Files are named `YYYY-MM-DD-HH-MM-SS.fit`
- Reverse geocoding calls OSM Nominatim with a 1-second delay per request (fair use policy)
- Pass `--check-existing` (or `-c`) to check each file's `file_id` header (`serial_number`, `time_created`, `manufacturer`, `product`, `number`, `type`) against the `file_id` table in the database, skipping files already in the database and continuing to decode new files in a single pass. No flag will query the max timestamp in the database and insert activities only after that timestamp.
- Pass `--dry-run` (or `-n`) with or without `-c` to preview which files would be parsed or skipped without writing to the database (and without making reverse-geocoding network requests):
  ```bash
  python3 parse_fit_watch.py -c -n
  ```
- Pass `--schema <name>` to target a specific PostgreSQL schema without editing `.env`.
- Pass `--verbose` (or `-v`) to enable stage timing logs and hang watchdog diagnostics (`timing.log`).

## Development

Install the dev tooling (test runner, linter, formatter, type checker) into your
virtualenv:

```bash
pip install -r requirements-dev.txt
```

Run the test suite from the repo root:

```bash
pytest
```

The suite decodes the bundled sample files under `example activities/` and
compares every produced DataFrame against a committed **golden baseline**
(`tests/baseline/`) with `pandas.testing.assert_frame_equal`, so any change that
alters decoded output fails fast. Tests do **not** require a database —
DB round-trip tests are marked `@pytest.mark.db` and skip automatically when
both `DATABASE_URL` and `DB_UI_LOCAL` are unset.

If you intentionally change decoded output, regenerate the baseline:

```bash
python tests/generate_baseline.py
```

Benchmark decode time and FIT frame usage over the sample set:

```bash
python tests/benchmark_decode.py --runs 8
```

Lint, format, and type-check (config in `pyproject.toml`):

```bash
ruff format .      # format
ruff check .       # lint (E, F, I, UP)
mypy helpers.py    # type-check
```

Readability is a primary goal: someone who understands `.fit` files should be
able to follow the parsing code. Optimizations must preserve decoded output
(the baseline is the source of truth) and must not trade legibility for speed.

## License

MIT

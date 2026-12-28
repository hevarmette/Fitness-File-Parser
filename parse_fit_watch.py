# parse_fit_watch.py
# New pipeline: Watch-only FIT files (no JSON)
# Uses newer SQL writer: write_sql_statement_to_file()

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from os import listdir
from os.path import isfile, join

import pandas as pd
import psycopg
import requests
from dotenv import load_dotenv

from db_insert import insert_activity, insert_table
from helpers import (
    FileIdKey,
    extract_date_from_filename_watch,
    file_id_df_to_key,
    get_after_date,
    get_conn,
    get_dataframes,
    get_existing_file_ids,
    is_watch_filename,
    peek_file_id_key,
)
from timing_log import StageTimer, configure_logging
from watch_files_to_sql import write_sql_statement_to_file

# -------------------------
# CONFIGURATION
# -------------------------
# NOTE: The database connection is created inside the __main__ entry point via
# get_conn(), not at import time. Importing this module must never touch the DB.
load_dotenv()


def reverse_geocode(lat: float, lon: float) -> tuple[str | None, str | None]:
    """
    Reverse geocode using OSM Nominatim.
    Returns (city, county).

    This function respects the OSM fair use policy by enforcing a 1-second delay.

    Args:
        lat (float): Latitude.
        lon (float): Longitude.

    Returns:
        tuple: (city, county) as strings, or (None, None) if the request fails
               or no address is found.
    """

    url = "https://nominatim.openstreetmap.org/reverse"
    params = {
        "lat": lat,
        "lon": lon,
        "format": "json",
        "zoom": 10,
        "addressdetails": 1,
    }

    try:
        # OSM fair use policy — 1 request per second minimum
        time.sleep(1)

        response = requests.get(
            url,
            params=params,
            headers={
                "User-Agent": os.getenv(
                    "NOMINATIM_USER_AGENT",
                    "ActivityCalendarFitParser/1.0 (https://calendar.yourdomain.com)",
                )
            },
            timeout=5,
        )
        response.raise_for_status()
        data = response.json()

        addr = data.get("address", {})
        city = addr.get("city") or addr.get("town") or addr.get("village")
        county = addr.get("county")

        return city, county

    except Exception as e:
        print("Reverse geocode failed:", e)
        return None, None


def build_default_activity_name(session_df: pd.DataFrame, activity_df: pd.DataFrame) -> str:
    """
    Generates default activity name based on location and sport type.

    Logic:
    - If the activity was based on a structured workout, use the workout title
      (FIT ``workout.wkt_name``, e.g. "5x(400m, 300m, 200m)")
    - Otherwise "{City} {Sport}"
    - Or "{County} {Sport}"
    - Sport replaced with 'Multisport' if activity_df.num_sessions > 1

    Args:
        session_df (pd.DataFrame): DataFrame containing session data (lat/lon/sport).
        activity_df (pd.DataFrame): DataFrame containing activity summary (num_sessions).
            ``activity_df.attrs["workout_name"]`` holds the workout title, if any.

    Returns:
        str: A formatted string for the activity name (e.g., "London Running").
    """

    # ---------- Workout title ----------
    # A workout-based activity is better described by its workout than by its
    # location, so this skips the reverse-geocode request entirely.
    workout_name = activity_df.attrs.get("workout_name")
    if workout_name:
        return str(workout_name)

    # ---------- Activity Type ----------
    # Default to 1 for a fallback
    num_sessions = 1

    if "num_sessions" in activity_df.columns:
        num_sessions = activity_df.iloc[0]["num_sessions"]

    if num_sessions > 1:
        sport_name = "Multisport"
    else:
        sport_name = session_df.get("sport", ["Unknown"])[0].title()

    # ---------- Location ----------
    lat = session_df.get("start_position_lat", [None])[0]
    lon = session_df.get("start_position_long", [None])[0]

    if lat is None or lon is None:
        print("Unknown Location")
        return f"{sport_name}"

    city, county = reverse_geocode(lat, lon)

    if city:
        location = city
    elif county:
        location = county
    else:
        print("Unknown Location")
        return f"{sport_name}"

    return f"{location} {sport_name}"


def db_insert_dataframe(
    df: pd.DataFrame, table: str, conn: psycopg.Connection, return_id: bool = False
) -> int | bool | None:
    """
    Inserts a DataFrame into Postgres using parameterized statements.

    Args:
        df (pd.DataFrame): The DataFrame to insert.
        table (str): The target SQL table name.
        conn (psycopg.connection): The database connection object.
        return_id (bool, optional): If True, inserts the ``activity`` row and
                                    returns its generated activity_id.

    Returns:
        int | bool | None:
            - The new activity_id (int) if return_id=True and success.
            - True if bulk insert success.
            - None on failure, conflict (no ID returned), or empty DataFrame.
    """
    if df.empty:
        return None

    if return_id:
        # Activity is inserted first to generate the FK the child tables need.
        return insert_activity(df, conn)

    return True if insert_table(df, table, conn) else None


def apply_activity_id_to_dfs(activity_id: int, dfs: list[pd.DataFrame]) -> None:
    """
    Assigns the given activity_id to a list of DataFrames.

    Args:
        activity_id (int): The activity ID to assign.
        dfs (list): A list of pandas DataFrames to update.
    """
    for df in dfs:
        df["activity_id"] = activity_id


def insert_or_fallback(df: pd.DataFrame, table: str) -> None:
    """
    Attempts to insert a DataFrame into the database.
    If the database insert fails (returns None), it falls back to writing
    an SQL file to disk.

    Args:
        df (pd.DataFrame): The DataFrame to insert.
        table (str): The target table name.
    """
    if not df.empty:
        ok = db_insert_dataframe(df, table, conn)
        if ok is None:
            print(f"Falling back to SQL file for {table}...")
            write_sql_statement_to_file(df, table)
    else:
        print(f"Skipped {table} because it was empty")


# ----------------------------------------
# MAIN LOGIC FOR WATCH FILES
# ----------------------------------------

if __name__ == "__main__":
    """
    Unlike the parse fit garmin connect, this will only work with a database connection because this logic expects activity IDs to be created in the database.
    If an activity fails to insert for whatever reason, the file will be written with a made up activity id, and this is intended for testing purposes to check the SQL is valid.
    """
    parser = argparse.ArgumentParser(description="Parse watch FIT files into PostgreSQL.")
    parser.add_argument(
        "-c",
        "--check-existing",
        action="store_true",
        help="Check if file_id already exists in the DB instead of filtering by after_date.",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Simulate run without parsing full records or inserting into the database.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose timing logs and hang watchdog diagnostics.",
    )
    parser.add_argument(
        "--schema",
        default=None,
        help="Target PostgreSQL schema (overrides SCHEMA env var).",
    )
    args = parser.parse_args()
    configure_logging(verbose=args.verbose)

    # Secondary logic: check if file_id already exists in the DB instead of after_date.
    CHECK_DB_FOR_EXISTING = args.check_existing

    raw_dir = os.getenv("FIT_DIR")
    if not raw_dir:
        raise RuntimeError("FIT_DIR is not set in the environment or .env")
    dir = os.path.expandvars(raw_dir)
    file_extension = ".fit"

    # Connect exactly once per run. `conn` is module-global so insert_or_fallback
    # (which reads the module-level `conn`) uses this same connection.
    conn = get_conn(schema=args.schema)
    try:
        # Get all watch .fit files in the directory
        files = [f for f in listdir(dir) if isfile(join(dir, f)) and is_watch_filename(f)]

        existing_file_ids: set[FileIdKey] | None = None
        if CHECK_DB_FOR_EXISTING:
            existing_file_ids = get_existing_file_ids(conn)
            filtered_files = files
        else:
            after_date = get_after_date(conn)
            today = datetime.now(timezone.utc)
            filtered_files = [
                f for f in files if after_date < extract_date_from_filename_watch(f) <= today
            ]

        if args.dry_run:
            print(f"\n[DRY RUN] Evaluating {len(filtered_files)} file(s)...")
            would_parse = []
            for file in filtered_files:
                fname = join(dir, file)
                if CHECK_DB_FOR_EXISTING:
                    key = peek_file_id_key(fname)
                    if existing_file_ids is not None and key in existing_file_ids:
                        print(f"[SKIP] {file}: file_id already exists in database.")
                    else:
                        print(f"[WOULD PARSE] {file}")
                        would_parse.append(file)
                        if existing_file_ids is not None and key is not None:
                            existing_file_ids.add(key)
                else:
                    print(f"[WOULD PARSE] {file}")
                    would_parse.append(file)

            print("\n[DRY RUN SUMMARY]")
            print(f"Total files evaluated: {len(filtered_files)}")
            print(f"Files that would be parsed: {len(would_parse)}")
            print(f"Files that would be skipped: {len(filtered_files) - len(would_parse)}")
            sys.exit(0)

        # Process each file individually
        fallback_id = 1000000000
        for file in filtered_files:
            fname = join(dir, file)
            # Per-stage timing + hang watchdog for this file (see timing_log.py).
            timer = StageTimer(file, watch_hangs=True)

            # Parse FIT file into DataFrames (or stop after the file_id header frame
            # if CHECK_DB_FOR_EXISTING is True and the file_id already exists in the DB).
            lap_df, record_df, file_id_df, activity_df, session_df, length_df, event_df = (
                get_dataframes(fname, existing_file_ids=existing_file_ids)
            )
            timer.lap("decode total (get_dataframes)")

            if activity_df.empty:
                print(f"[SKIP] {file}: file_id already exists in database.")
                timer.finish("skipped: file_id already in database")
                continue

            # Pre-process Activity DF:
            # Aggregate totals from Session DF and generate a descriptive name
            # the following only works with one activity per activity_df and therefore one activity in session_df
            activity_df.loc[0, "adjusted_distance"] = session_df["total_distance"].sum()
            activity_df.loc[0, "adjusted_duration"] = session_df["total_timer_time"].sum()
            activity_df.loc[0, "activity_name"] = build_default_activity_name(
                session_df, activity_df
            )
            # Feel / effort the user entered on the watch (None if skipped -> NULL in the DB).
            # Only assigned when present so the columns stay absent otherwise.
            if activity_df.attrs.get("workout_feel") is not None:
                activity_df.loc[0, "workout_feel"] = activity_df.attrs["workout_feel"]
            if activity_df.attrs.get("workout_rpe") is not None:
                activity_df.loc[0, "effort"] = activity_df.attrs["workout_rpe"]
            timer.lap("activity name (may reverse geocode)")

            # ---------------------------
            # Insert ACTIVITY first
            # ---------------------------
            # We insert Activity first to generate the Foreign Key (activity_id) needed for other tables
            print("Inserting activity...")

            new_activity_id = db_insert_dataframe(activity_df, "activity", conn, return_id=True)
            timer.lap("insert activity")
            # NOTE: This line forces the fallback logic regardless of success.
            # new_activity_id = None

            if new_activity_id is None:
                # ------------------------------------------
                # DB FAILED → FALLBACK FOR *ALL* TABLES
                # ------------------------------------------
                # If the main activity cannot be created in the DB, we cannot insert
                # child records (laps, records, etc.) due to FK constraints.
                # We dump everything to SQL files instead.
                print("Activity insert failed. Falling back to SQL files for all tables...")

                # Use fallback id from before the for loop. Therefore, cannot use these files for the db yet
                activity_df["activity_id"] = fallback_id

                # ensure other tables also use 0
                apply_activity_id_to_dfs(
                    fallback_id,
                    [file_id_df, lap_df, record_df, session_df, length_df, event_df],
                )

                # write all tables to SQL files
                write_sql_statement_to_file(activity_df, "activity")
                write_sql_statement_to_file(file_id_df, "file_id")
                write_sql_statement_to_file(lap_df, "lap")
                write_sql_statement_to_file(record_df, "record")
                write_sql_statement_to_file(session_df, "session")
                write_sql_statement_to_file(length_df, "length")
                write_sql_statement_to_file(event_df, "event")
                timer.lap("write SQL files (all tables)")

                print("Skipped DB inserts for this file due to activity failure.\n")
                fallback_id += 1

            else:
                # ---------------------------
                # Apply activity_id
                # ---------------------------
                # If Activity insert succeeded, propagate the new ID to all child DataFrames
                apply_activity_id_to_dfs(
                    new_activity_id,
                    [file_id_df, lap_df, record_df, session_df, length_df, event_df],
                )

                # ---------------------------
                # Insert OTHER tables
                # ---------------------------
                # Attempt DB insert for children, falling back to SQL file individually if needed
                insert_or_fallback(file_id_df, "file_id")
                timer.lap("insert file_id", rows=len(file_id_df))
                insert_or_fallback(lap_df, "lap")
                timer.lap("insert lap", rows=len(lap_df))
                insert_or_fallback(record_df, "record")
                timer.lap("insert record", rows=len(record_df))
                insert_or_fallback(session_df, "session")
                timer.lap("insert session", rows=len(session_df))
                insert_or_fallback(length_df, "length")
                timer.lap("insert length", rows=len(length_df))
                insert_or_fallback(event_df, "event")
                timer.lap("insert event", rows=len(event_df))
                # NOTE: session parser is using float definitions right now
                if existing_file_ids is not None:
                    file_key = file_id_df_to_key(file_id_df)
                    if file_key is not None:
                        existing_file_ids.add(file_key)

            timer.finish()
    finally:
        conn.close()

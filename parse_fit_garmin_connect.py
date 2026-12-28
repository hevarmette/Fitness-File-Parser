# parse_fit_garmin_connect.py
from __future__ import annotations

# This file handles Garmin Connect files (summary JSON + FIT)
import argparse
import os
import sys
from datetime import datetime, timezone
from os import listdir
from os.path import isfile, join
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg
from dotenv import load_dotenv

from db_insert import insert_activity, insert_table
from helpers import (
    extract_date_from_filename_connect,
    get_after_date,
    get_conn,
    get_dataframes,
    get_existing_activity_ids,
    get_json_info,
    get_user_activity_details,
    is_connect_filename,
)
from timing_log import StageTimer, configure_logging
from watch_files_to_sql import write_sql_statement_to_file

# pd.set_option("display.max_columns", None)


def load_dataframe_to_postgres(df: pd.DataFrame, table: str, _conn: psycopg.Connection) -> bool:
    """
    Sends a decoded DataFrame directly to PostgreSQL using parameterized inserts.

    Values are bound via psycopg placeholders (executemany, or COPY for the
    large ``record`` table), so NaN/NaT become SQL NULL and text is safe from
    apostrophes / SQL-like content. The ``activity`` table keeps its
    ``ON CONFLICT (activity_id) DO NOTHING`` behavior.

    Args:
        df (pd.DataFrame): data of table to upload
        table (str): table name of table for insertion
        _conn (psycopg.Connection): postgres connection

    Returns:
        bool: True on success (or empty DataFrame), False on failure.
    """
    if df.empty:
        print(f"[SKIP] {table}: dataframe is empty.")
        return True

    # Garmin Connect files carry their own activity_id (from the filename), so
    # the activity row is inserted with that id; a conflict is a no-op success.
    if table == "activity":
        insert_activity(df, _conn)
        return True

    return insert_table(df, table, _conn)


def insert_or_fallback(
    df: pd.DataFrame, table: str, just_write_sql_file: bool, _conn: psycopg.Connection | None
) -> None:
    """
    Directly inserts data to database or it will simply write a file to local if anything fails
    are if the flag is to only write the file

    :param df pd.DataFrame: data to write
    :param table string: table name to write to
    :param just_write_sql_file bool: flag to only write the file
    :param _conn connection: postgres connection
    """
    if just_write_sql_file:
        write_sql_statement_to_file(df, table)
    else:
        if not df.empty:
            ok = load_dataframe_to_postgres(df, table, _conn)
            if not ok:
                print(f"Falling back to SQL file for {table}...")
                write_sql_statement_to_file(df, table)
        else:
            print(f"Skipped {table} because it was empty")


# ------------------------------------
# GARMIN CONNECT MAIN LOGIC
# ------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Parse Garmin Connect FIT + JSON files into DB.")
    parser.add_argument(
        "-c",
        "--check-existing",
        action="store_true",
        help="Check if activity_id already exists in the DB instead of filtering by after_date.",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Simulate run without parsing files or inserting into the database.",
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

    # Flag to only write sql, does not require connection to a database. Otherwise connect to db.
    ONLY_WRITE_FILE = False
    # Secondary logic: check if activity_id already exists in the DB instead of after_date.
    CHECK_DB_FOR_EXISTING = args.check_existing
    existing_ids: set[int] = set()
    if not ONLY_WRITE_FILE:
        conn = get_conn(schema=args.schema)
        if CHECK_DB_FOR_EXISTING:
            existing_ids = get_existing_activity_ids(conn)
        else:
            after_date = get_after_date(conn)
            print(after_date)
    else:
        conn = None
        after_date = datetime(2021, 3, 1, 0, 0, 0, tzinfo=timezone.utc)
        print(after_date)

    try:
        # Directory to read .fit and .json_summary files from
        load_dotenv()
        # FIT_DIR needs to be in .env file
        raw_dir = os.getenv("FIT_DIR")
        if not raw_dir:
            raise RuntimeError("FIT_DIR is not set in the environment or .env")
        dir = os.path.expandvars(raw_dir)
        file_extension = ".fit"

        # Optional to only insert files between a certain date
        today = datetime.now(ZoneInfo("America/Chicago"))  # .date()

        # Get all Garmin Connect .fit files in the directory
        files = [f for f in listdir(dir) if isfile(join(dir, f)) and is_connect_filename(f)]

        filtered_files = []
        if not ONLY_WRITE_FILE and CHECK_DB_FOR_EXISTING:
            for f in files:
                file_activity_id = get_user_activity_details(f)
                if file_activity_id is not None and int(file_activity_id) not in existing_ids:
                    filtered_files.append(f)
                else:
                    print(f"[SKIP] {f}: activity_id {file_activity_id} already exists in database.")
        else:
            filtered_files = [
                f for f in files if after_date < extract_date_from_filename_connect(f) <= today
            ]

        if args.dry_run:
            print("\n[DRY RUN SUMMARY]")
            print(f"Total files evaluated: {len(files)}")
            print(f"Files that would be parsed: {len(filtered_files)}")
            print(f"Files that would be skipped: {len(files) - len(filtered_files)}")
            for f in filtered_files:
                file_act_id = get_user_activity_details(f)
                print(f"  [WOULD PARSE] {f} (activity_id: {file_act_id})")
            sys.exit(0)

        errors = []

        # this can be changed to the files list to insert every activity
        for file in filtered_files:
            fname = join(dir, file)
            json_file = fname.replace(file_extension, "_summary.json")

            activity_id = get_user_activity_details(fname)
            # Per-stage timing + hang watchdog for this file (see timing_log.py).
            timer = StageTimer(file, watch_hangs=True)

            try:
                # this will only fail if activity_df fails
                (
                    lap_df,
                    record_df,
                    file_id_df,
                    activity_df,
                    session_df,
                    length_df,
                    event_df,
                ) = get_dataframes(fname, activity_id)
                timer.lap("decode total (get_dataframes)")

            except Exception as e:
                # if getting an activity fails, then we skip the rest of the information,
                # because activity is the main table with the primary key, activity_id
                # we want to save errors to a log file and continue with other activities
                print(f"[ERROR] Skipping file {activity_id}. Reason: {e}")
                log_file_path = os.path.join(os.path.dirname(__file__), "errors.txt")
                with open(log_file_path, "a") as log_file:
                    log_file.write(f"\n{activity_id} - SKIPPED FILE: {e}")
                timer.finish("skipped: decode failed")
                continue  # move to next file

            # Gets metadata from json file. Such as activity name, description, and adjusted metrics
            json_info_df = pd.DataFrame(get_json_info(json_file), index=[0])
            activity_df_fixed = pd.concat([activity_df, json_info_df], axis=1)
            timer.lap("read summary json")

            # save to db or write to file
            print(f"Loading activity {activity_id} . . .")
            for table_name, table_df in (
                ("activity", activity_df_fixed),
                ("file_id", file_id_df),
                ("lap", lap_df),
                ("record", record_df),
                ("session", session_df),
                ("length", length_df),
                ("event", event_df),
            ):
                insert_or_fallback(table_df, table_name, ONLY_WRITE_FILE, conn)
                timer.lap(f"insert {table_name}", rows=len(table_df))
            if not ONLY_WRITE_FILE and CHECK_DB_FOR_EXISTING and activity_id is not None:
                existing_ids.add(int(activity_id))
            timer.finish()
        print("Done")
    finally:
        if conn is not None:
            conn.close()

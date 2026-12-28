# helpers.py
# Shared utilities, constants, FIT parsing helpers, and DataFrame construction

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import fitdecode
import numpy as np
import pandas as pd
import psycopg
from dateutil import parser
from dotenv import load_dotenv
from psycopg import sql as psycopg_sql

from timing_log import StageTimer, is_timing_enabled

# -------------------------
# COLUMN DEFINITIONS
# -------------------------

record = [
    "latitude",
    "longitude",
    "lap",
    "altitude",
    "timestamp",
    "heart_rate",
    "cadence",
    "fractional_cadence",
    "enhanced_speed",
    "distance",
]

lap = [
    "number",
    "start_time",
    "total_distance",
    "total_timer_time",
    "total_ascent",
    "total_descent",
    "avg_heart_rate",
    "max_heart_rate",
    "avg_step_length",
    "avg_stance_time",
    "avg_stance_time_balance",
    "avg_running_cadence",
    "avg_vertical_oscillation",
    "avg_vertical_ratio",
    "avg_power",
    "max_power",
    "normalized_power",
]

file_id = ["serial_number", "time_created", "manufacturer", "product", "number", "type"]

activity = [
    "timestamp",
    "total_timer_time",
    "local_timestamp",
    "num_sessions",
    "type",
    "event",
    "event_type",
    "event_group",
]

session = [
    "start_position_lat",
    "start_position_long",
    "nec_long",
    "swc_lat",
    "swc_long",
    "nec_lat",
    "timestamp",
    "start_time",
    "total_elapsed_time",
    "total_timer_time",
    "total_distance",
    "total_strokes",
    "message_index",
    "total_calories",
    "total_fat_calories",
    "enhanced_avg_speed",
    "avg_speed",
    "enhanced_max_speed",
    "max_speed",
    "avg_power",
    "max_power",
    "total_ascent",
    "total_descent",
    "first_lap_index",
    "num_laps",
    "event",
    "event_type",
    "sport",
    "sub_sport",
    "avg_heart_rate",
    "max_heart_rate",
    "avg_cadence",
    "max_cadence",
    "total_training_effect",
    "event_group",
    "trigger",
    "pool_length",
    "pool_length_unit",
]

length = [
    "timestamp",
    "start_time",
    "message_index",
    "total_timer_time",
    "total_strokes",
    "avg_speed",
    "swim_stroke",
    "length_type",
]

event = ["timestamp", "event", "event_type", "data", "event_group"]

# Message names get_dataframes actually consumes. The seven schema tables plus
# `workout_step`, which carries the per-step `intensity` values (warmup / active
# / rest / recovery / cooldown) that the lap intensity-matching logic depends on.
# `lap` supplies both `intensity` and `wkt_step_index`; `workout_step` supplies
# only `intensity`. `workout` carries `wkt_name`, the title of the structured
# workout the activity was based on (e.g. "5x(400m, 300m, 200m)"); it is exposed
# on `activity_df.attrs["workout_name"]` rather than as a table column. Any frame
# whose name is not in this set contributes nothing to the decoded output and can
# be skipped early.
WANTED_MESSAGE_NAMES: frozenset[str] = frozenset(
    {
        "record",
        "lap",
        "file_id",
        "activity",
        "session",
        "length",
        "event",
        "workout_step",
        "workout",
    }
)

DIVISOR = (2**32) / 360
# -------------------------
# UTILITY FUNCTIONS
# -------------------------


def isNan(num: object) -> bool:
    """
    Checks if a value is NaN (Not a Number).

    Args:
        num: The value to check.

    Returns:
        bool: True if the value is NaN, False otherwise.
    """
    return num != num


def unique(list1: list) -> list:
    """
    Returns a list of unique elements from the input list, preserving order.

    Args:
        list1 (list): The input list.

    Returns:
        list: A list containing unique elements.
    """
    unique_list = pd.Series(list1).drop_duplicates().tolist()
    return unique_list


def get_json_info(file: str) -> dict[str, Any] | None:
    """
    Reads _summary.json Garmin Connect files with desired key mappings.

    Extracts specific fields (distance, duration, workout feel, etc.) from
    the JSON structure and maps them to a flat dictionary.

    Args:
        file (str): Path to the JSON file.

    Returns:
        dict: A dictionary containing the extracted and mapped information,
              or None if an error occurs.
    """
    desired_keys = [
        "summaryDTO.distance",
        "summaryDTO.duration",
        "summaryDTO.directWorkoutFeel",
        "summaryDTO.directWorkoutRpe",
        "eventTypeDTO.typeKey",
        "activityName",
        "description",
    ]
    key_mapping = {
        "summaryDTO.distance": "adjusted_distance",
        "summaryDTO.duration": "adjusted_duration",
        "summaryDTO.directWorkoutFeel": "workout_feel",
        "summaryDTO.directWorkoutRpe": "effort",
        "eventTypeDTO.typeKey": "category",
        "activityName": "activity_name",
        "description": "description",
    }

    try:
        with open(file, encoding="utf-8") as json_file:
            data = json.load(json_file)

        extracted_info = {
            key_mapping[key]: get_nested_value(data, key.split(".")) for key in desired_keys
        }
        return extracted_info

    except Exception as e:
        print(f"Error processing file {file}: {e}")
        return None


def get_nested_value(data: dict | list, keys_chain: list[str]) -> Any:
    """
    Retrieves a value from a nested dictionary or list using a chain of keys.

    Args:
        data (dict | list): The nested data structure.
        keys_chain (list): A list of keys/indices to traverse.

    Returns:
        Any: The found value, or None if a key/index is missing or invalid.
    """
    value = data
    for sub_key in keys_chain:
        if isinstance(value, dict) and sub_key in value:
            value = value[sub_key]
        elif isinstance(value, list) and sub_key.isdigit():
            idx = int(sub_key)
            value = value[idx] if idx < len(value) else None
        else:
            return None
    return value


def get_user_activity_details(file: str) -> str:
    """
    Returns the activity id for an activity based on the filename.

    Args:
        file (str): The file path.

    Returns:
        str: The extracted activity ID.
    """
    name = os.path.basename(file)
    activity_id = name.split("_")[1]
    if "." in activity_id:
        activity_id = activity_id.split(".")[0]
    return activity_id


def extract_date_from_filename_connect(filename: str) -> datetime:
    """
    Extracts the date from a Garmin Connect filename.
    Format expected: Date with datetime

    Args:
        filename (str): The filename string.

    Returns:
        datetime.datetime: The extracted datetime object.
    """
    date_str = filename.split("_")[0]
    return parser.isoparse(date_str.replace(".", ":"))
    # return datetime.strptime(date_str, "%Y-%m-%d").date()


def extract_date_from_filename_watch(filename: str) -> datetime:
    """
    Extracts the date from a generic watch filename.
    Format expected: YYYY-MM-DD-HH-MM-SS.fit

    Args:
        filename (str): The filename string.

    Returns:
        datetime.datetime: The extracted datetime object.
    """
    date_str = filename.split(".")[0]
    return datetime.strptime(date_str, "%Y-%m-%d-%H-%M-%S").replace(tzinfo=timezone.utc)


def is_watch_filename(filename: str) -> bool:
    """
    Checks if a filename matches the watch export naming convention (YYYY-MM-DD-HH-MM-SS.fit).

    Args:
        filename (str): The filename or path.

    Returns:
        bool: True if filename matches the watch convention, False otherwise.
    """
    return (
        re.match(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}\.fit$", os.path.basename(filename))
        is not None
    )


def is_connect_filename(filename: str) -> bool:
    """
    Checks if a filename matches the Garmin Connect naming convention ({timestamp}_{activity_id}.fit).

    Args:
        filename (str): The filename or path.

    Returns:
        bool: True if filename matches the Garmin Connect convention, False otherwise.
    """
    return re.match(r"^.+_\d+\.fit$", os.path.basename(filename)) is not None


# -------------------------
# FIT DATA EXTRACTION HELPERS
# -------------------------


def get_fit_lap_data(frame: fitdecode.FitDataMessage) -> dict[str, Any]:
    """
    Extracts defined fields from a 'lap' FIT message frame.

    Args:
        frame (fitdecode.FitDataMessage): The FIT message frame.

    Returns:
        dict: Dictionary of extracted lap data.
    """
    data = {}
    for field in lap[1:]:
        if frame.has_field(field):
            data[field] = frame.get_value(field)
    return data


def get_fit_point_data(frame: fitdecode.FitDataMessage) -> dict[str, Any] | None:
    """
    Extracts defined fields from a 'record' FIT message frame.
    Specifically handles latitude/longitude extraction.

    Args:
        frame (fitdecode.FitDataMessage): The FIT message frame.

    Returns:
        dict: Dictionary of extracted record data, or None if coordinates are missing.
    """
    if not (frame.has_field("position_lat") and frame.has_field("position_long")):
        return None

    data = {}
    # renaming cols
    data["latitude"] = frame.get_value("position_lat")
    data["longitude"] = frame.get_value("position_long")

    # NOTE: This requires lat and long to be the first items in the list. I also skip the lap column to manually define it.
    for field in record[3:]:
        if frame.has_field(field):
            data[field] = frame.get_value(field)

    return data


def get_fit_other_data(col: list[str], frame: fitdecode.FitDataMessage) -> dict[str, Any]:
    """
    Generic extraction for other FIT message types (file_id, activity, etc.).

    Args:
        col (list): List of field names to extract.
        frame (fitdecode.FitDataMessage): The FIT message frame.

    Returns:
        dict: Dictionary of extracted data.
    """
    data = {}
    for field in col:
        if frame.has_field(field):
            data[field] = frame.get_value(field)
    return data


def create_safe_df(
    data: list[dict], columns: list[str], df_name: str, activity_id: str | None
) -> pd.DataFrame:
    """
    Creates a Pandas DataFrame safely, catching and logging any errors.

    Args:
        data (list): List of dictionaries containing data.
        columns (list): List of column names.
        df_name (str): Name of the DataFrame (for logging).
        activity_id (str): ID of the activity (for logging).

    Returns:
        pd.DataFrame: The created DataFrame, or an empty DataFrame on failure.
    """
    try:
        return pd.DataFrame(data, columns=columns)
    except Exception as e:
        # Log the specific failure immediately
        print(f"[WARNING] {df_name} failed for {activity_id}: {e}")
        log_path = os.path.join(os.path.dirname(__file__), "errors.txt")
        with open(log_path, "a") as f:
            f.write(f"\n{activity_id} - {df_name} failed: {e}")

        # Return an empty DataFrame so the variable exists
        return pd.DataFrame()


# -------------------------
# MAIN DATAFRAME CONSTRUCTOR
# -------------------------

FileIdKey = tuple[int | None, datetime | None, str | None, str | None, float | None, str | None]


def normalize_file_id_key(
    serial_number: Any,
    time_created: Any,
    manufacturer: Any,
    product: Any,
    number: Any,
    ftype: Any,
) -> FileIdKey:
    """
    Normalizes a ``file_id`` record into a hashable tuple so values decoded by
    ``fitdecode`` and values read back from PostgreSQL compare identically.

    Specifically:
    * ``time_created`` is normalized to a UTC-aware ``datetime`` (PostgreSQL
      returns ``timestamptz`` in the session timezone, while ``fitdecode``
      yields UTC).
    * ``product`` is normalized to ``str`` because ``fitdecode`` may yield an
      integer product code (e.g. ``4570``) whereas the ``file_id.product``
      column is ``character varying(50)`` (``'4570'``).

    Args:
        serial_number: Device serial number.
        time_created: File creation timestamp.
        manufacturer: Device manufacturer name.
        product: Device product identifier or name.
        number: Optional file number.
        ftype: FIT file type (e.g. ``'activity'``).

    Returns:
        FileIdKey: Normalized 6-tuple for set membership checks.
    """
    tc = pd.to_datetime(time_created, errors="coerce", utc=True)
    tc_val: datetime | None = None if pd.isna(tc) else tc.to_pydatetime()
    sn_val = None if pd.isna(serial_number) else int(serial_number)
    mfg_val = None if pd.isna(manufacturer) else str(manufacturer)
    prod_val = None if pd.isna(product) else str(product)
    num_val = None if pd.isna(number) else float(number)
    type_val = None if pd.isna(ftype) else str(ftype)
    return (sn_val, tc_val, mfg_val, prod_val, num_val, type_val)


def file_id_df_to_key(file_id_df: pd.DataFrame) -> FileIdKey | None:
    """
    Extracts a normalized :data:`FileIdKey` from the first row of ``file_id_df``.

    Args:
        file_id_df (pd.DataFrame): Decoded ``file_id`` DataFrame.

    Returns:
        FileIdKey | None: Normalized tuple, or ``None`` if ``file_id_df`` is empty.
    """
    if file_id_df.empty:
        return None
    row = file_id_df.iloc[0]
    return normalize_file_id_key(
        row.get("serial_number"),
        row.get("time_created"),
        row.get("manufacturer"),
        row.get("product"),
        row.get("number"),
        row.get("type"),
    )


def peek_file_id_key(fname: str) -> FileIdKey | None:
    """
    Reads only the ``file_id`` header frame from a FIT file without decoding
    the rest of the messages. Only used in the dry run.

    Args:
        fname (str): Path to the FIT file.

    Returns:
        FileIdKey | None: Normalized key if ``file_id`` is found, otherwise None.
    """
    with fitdecode.FitReader(fname) as fit_file:
        for frame in fit_file:
            if isinstance(frame, fitdecode.records.FitDataMessage) and frame.name == "file_id":
                fid_row = get_fit_other_data(file_id, frame)
                return normalize_file_id_key(
                    fid_row.get("serial_number"),
                    fid_row.get("time_created"),
                    fid_row.get("manufacturer"),
                    fid_row.get("product"),
                    fid_row.get("number"),
                    fid_row.get("type"),
                )
    return None


def get_dataframes(
    fname: str,
    activity_id: str | None = None,
    existing_file_ids: set[FileIdKey] | None = None,
) -> tuple[
    pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame
]:
    """
    Reads a FIT file and produces DataFrames for:
    lap, record, file_id, activity, session, length.

    This function iterates through the FIT file messages, aggregates data into lists,
    constructs DataFrames, and performs necessary data cleaning and type conversion
    (e.g., coordinate conversion, timestamp filling, intensity matching).

    When ``existing_file_ids`` is provided, the ``file_id`` header frame is
    checked against ``existing_file_ids`` as
    soon as it is read. If it matches an existing database entry, reading stops
    immediately and empty DataFrames are returned without decoding the rest of
    the file; otherwise, parsing continues through the rest of the open file.

    Args:
        fname (str): Path to the FIT file.
        activity_id (str, optional): The ID to assign to the rows in the DataFrames.
        existing_file_ids (set[FileIdKey], optional): Normalized ``file_id``
            tuples already present in the database for single-pass early exit.

    Returns:
        tuple: A tuple containing (lap_df, record_df, file_id_df, activity_df, session_df, length_df, event_df).
    """

    # Initialize data containers
    record_data = []
    lap_data = []
    lap_no = 1
    file_id_data = []
    activity_data = []
    session_data = []
    length_data = []
    event_data = []
    # Lap intensity (warmup / active / rest / recovery / cooldown / interval) comes from
    # the lap's own `intensity` field. When a lap lacks one but names a workout step
    # (`wkt_step_index`), it falls back to that step's intensity, taken from the
    # `workout_step` messages keyed by their `message_index`.
    lap_intensity: list[str | None] = []
    lap_step_index: list[int | None] = []
    step_intensity: dict[int | None, str | None] = {}
    # Whether any lap / workout_step carried an `intensity` field (else no column is added)
    has_intensity = False
    # Title of the structured workout the activity was based on (`workout.wkt_name`),
    # if any. Not a schema column, so it is attached to activity_df.attrs below.
    workout_name: str | None = None
    # Self-reported `workout_feel` (0-100 in steps of 25) and `workout_rpe` (perceived
    # effort, 10-100 i.e. RPE x 10) the user can enter on the watch after an activity.
    # They live on the `session` message and are None when the prompt was skipped.
    # Same scales as Garmin Connect's directWorkoutFeel / directWorkoutRpe, so they
    # map to `activity.workout_feel` / `activity.effort`. Exposed via activity_df.attrs.
    workout_feel: int | None = None
    workout_rpe: int | None = None

    # Diagnostics only (see timing_log.py): how many frames of each message name the
    # file holds, and per-stage durations, to tell whether a slow file is slow
    # because it is huge / full of unused frames, or because a later stage is slow.
    timing_enabled = is_timing_enabled()
    timer = StageTimer(os.path.basename(fname))
    message_counts: Counter[str] | None = Counter() if timing_enabled else None

    # Iterate through the FIT file. `fitdecode` yields every frame type in the
    # file, but the schema only uses the names in WANTED_MESSAGE_NAMES. We skip
    # unwanted data messages early so intensity/wkt_step_index probing and the
    # per-name dispatch below only run on frames that can contribute output.
    # NOTE: `workout_step` is intentionally kept: it carries the `intensity`
    # values the lap intensity-matching logic relies on (see below).
    with fitdecode.FitReader(fname) as fit_file:
        for frame in fit_file:
            if not isinstance(frame, fitdecode.records.FitDataMessage):
                continue

            if message_counts is not None:
                message_counts[frame.name] += 1

            if frame.name not in WANTED_MESSAGE_NAMES:
                continue

            if frame.name in ("lap", "workout_step") and frame.has_field("intensity"):
                has_intensity = True

            if frame.name == "workout_step":
                step_intensity[frame.get_value("message_index")] = frame.get_value(
                    "intensity", fallback=None
                )

            # Sort data into respective lists based on frame name
            if frame.name == "record":
                record_point = get_fit_point_data(frame)
                # in rare cases, a record might return No data which will cause issues when making the record pandas dataframe, so we check before keeping the data
                if record_point is not None:
                    record_data.append(record_point)

            elif frame.name == "lap":
                lap_obj = get_fit_lap_data(frame)
                lap_obj["number"] = lap_no
                lap_data.append(lap_obj)
                lap_intensity.append(frame.get_value("intensity", fallback=None))
                lap_step_index.append(frame.get_value("wkt_step_index", fallback=None))
                lap_no += 1

            elif frame.name == "file_id":
                fid_row = get_fit_other_data(file_id, frame)
                if existing_file_ids is not None and fid_row.get("time_created") is not None:
                    key = normalize_file_id_key(
                        fid_row.get("serial_number"),
                        fid_row.get("time_created"),
                        fid_row.get("manufacturer"),
                        fid_row.get("product"),
                        fid_row.get("number"),
                        fid_row.get("type"),
                    )
                    if key in existing_file_ids:
                        empty = pd.DataFrame()
                        return empty, empty, empty, empty, empty, empty, empty
                file_id_data.append(fid_row)

            elif frame.name == "activity":
                activity_data.append(get_fit_other_data(activity, frame))

            elif frame.name == "session":
                # Semicircle -> degree conversion for lat/long happens once,
                # vectorized, in post-processing below (not per-frame here).
                session_data.append(get_fit_other_data(session, frame))
                # Multisport files have several sessions; keep the first value entered.
                if workout_feel is None:
                    workout_feel = frame.get_value("workout_feel", fallback=None)
                if workout_rpe is None:
                    workout_rpe = frame.get_value("workout_rpe", fallback=None)

            elif frame.name == "length":
                length_data.append(get_fit_other_data(length, frame))

            elif frame.name == "event":
                event_data.append(get_fit_other_data(event, frame))

            elif frame.name == "workout":
                # Some files contain a `workout` message with no name; keep None then.
                workout_name = frame.get_value("wkt_name", fallback=None) or None

    if message_counts is not None:
        frames_used = sum(n for name, n in message_counts.items() if name in WANTED_MESSAGE_NAMES)
        timer.lap(
            "read FIT frames",
            file_kb=os.path.getsize(fname) // 1024,
            frames_iterated=sum(message_counts.values()),
            frames_used=frames_used,
            most_common=dict(message_counts.most_common(3)),
        )

    # Build DataFrames
    lap_df = create_safe_df(lap_data, lap, "lap_df", activity_id)

    # Label each lap with its intensity: the lap's own value, else the intensity of the
    # workout step it belongs to, else None.
    if has_intensity:
        lap_df["intensity"] = [
            own if own is not None else step_intensity.get(step)
            for own, step in zip(lap_intensity, lap_step_index)
        ]

    timer.lap(
        "lap df + intensity matching",
        laps=len(lap_df),
        workout_steps=len(step_intensity),
    )

    # stop if activity df is failed
    try:
        activity_df = pd.DataFrame(activity_data, columns=activity)
    except Exception as e:
        raise ValueError(f"CRITICAL: activity_df failed: {e}")
    # Metadata only: DataFrame.attrs does not add a column, so the decoded
    # activity table and the SQL written from it are unchanged.
    activity_df.attrs["workout_name"] = workout_name
    activity_df.attrs["workout_feel"] = workout_feel
    activity_df.attrs["workout_rpe"] = workout_rpe
    record_df = create_safe_df(record_data, record, "record_df", activity_id=activity_id)
    file_id_df = create_safe_df(file_id_data, file_id, "file_id_df", activity_id=activity_id)
    session_df = create_safe_df(session_data, session, "session_df", activity_id=activity_id)
    length_df = create_safe_df(length_data, length, "length_df", activity_id=activity_id)
    event_df = create_safe_df(event_data, event, "event_df", activity_id=activity_id)
    timer.lap("build DataFrames", records=len(record_df), lengths=len(length_df))

    # Post-processing: Date formatting and fallbacks
    if not file_id_df.empty and "time_created" in file_id_df.columns:
        # 'errors="coerce"' turns invalid formats into NaT (Not a Time)
        file_id_df["time_created"] = pd.to_datetime(
            file_id_df["time_created"], errors="coerce", utc=True
        )

        if pd.isna(file_id_df.iloc[0]["time_created"]):
            if not activity_df.empty and "timestamp" in activity_df.columns:
                fallback_time = pd.to_datetime(activity_df.iloc[0]["timestamp"], utc=True)
                file_id_df.loc[0, "time_created"] = fallback_time

        if existing_file_ids is not None:
            fallback_key = file_id_df_to_key(file_id_df)
            if fallback_key is not None and fallback_key in existing_file_ids:
                empty = pd.DataFrame()
                return empty, empty, empty, empty, empty, empty, empty

    # NOTE: converting lat and long from ints into floats.
    lat_long_cols_session = session[:6]
    session_df[lat_long_cols_session] = session_df[lat_long_cols_session].astype(float) / DIVISOR

    lat_long_cols_record = ["latitude", "longitude"]
    record_df[lat_long_cols_record] = record_df[lat_long_cols_record].astype(float) / DIVISOR

    # NOTE: calculating lap numbers for record df based if the distance has surpassed the cumulative distance for each lap from the lap df
    if not record_df.empty:
        lap_bounds = lap_df["total_distance"].cumsum().values
        lap_indices = np.searchsorted(lap_bounds, record_df["distance"].values)
        record_df["lap"] = lap_indices + 1

    # Counting swimming laps to start at 1 and increment only at active lengths
    # (recovery/rest lengths repeat the previous count). This is the running
    # number of active lengths seen so far, so a cumulative sum of the
    # `length_type == "active"` flag reproduces the original per-row decrement
    # loop exactly (int64, starting at 1 on the first active length).
    # Guard the empty (non-swim) case so the untouched object-dtype column is
    # preserved, matching the original `message_index + 1` no-op on empty frames.
    if not length_df.empty:
        length_df["message_index"] = (length_df["length_type"] == "active").cumsum()

    # This should only be true for files from garmin connect.
    if activity_id:
        for df in (
            lap_df,
            record_df,
            file_id_df,
            activity_df,
            session_df,
            length_df,
            event_df,
        ):
            df["activity_id"] = activity_id

    # it seems some manual activities from garmin connect will be missing some timestamps,
    # so we will try filling any missing timestamps from the activity table with timestamps
    # from the session table
    if pd.isna(activity_df["timestamp"]).any():
        earliest_time = session_df["start_time"].min()
        activity_df["timestamp"] = activity_df["timestamp"].fillna(earliest_time)

    timer.lap("post-processing", records=len(record_df))

    return lap_df, record_df, file_id_df, activity_df, session_df, length_df, event_df


def resolve_database_url() -> str:
    """Resolve the PostgreSQL connection string from ``DATABASE_URL`` or ``DB_UI_LOCAL``."""
    load_dotenv()
    database_url = (os.getenv("DATABASE_URL") or os.getenv("DB_UI_LOCAL") or "").strip()
    if not database_url:
        raise RuntimeError(
            "Neither DATABASE_URL nor DB_UI_LOCAL is set in the environment or .env"
        )
    return database_url


def connect_kwargs_for_url(database_url: str) -> dict[str, str]:
    """Return TLS connect kwargs for remote hosts unless already configured."""
    if "sslmode=" in database_url:
        return {}
    if os.getenv("DB_SSL", "").strip().lower() == "false":
        return {}
    hostname = (urlparse(database_url).hostname or "").lower()
    if hostname and hostname not in ("localhost", "127.0.0.1", "::1"):
        return {"sslmode": "require"}
    return {}


def get_conn(schema: str | None = None) -> psycopg.Connection:
    """
    Connect to PostgreSQL using ``DATABASE_URL`` (falling back to ``DB_UI_LOCAL``)
    and set ``search_path`` to the target schema plus ``public``.

    Args:
        schema (str, optional): Target schema name. Defaults to ``SCHEMA`` env var
            or ``"public"``.

    Returns:
        psycopg.Connection: Open PostgreSQL connection.
    """
    database_url = resolve_database_url()
    connect_kwargs = connect_kwargs_for_url(database_url)
    target_schema = (schema or os.getenv("SCHEMA") or "public").strip()

    sslmode = connect_kwargs.get("sslmode")
    conn = (
        psycopg.connect(database_url, sslmode=sslmode)
        if sslmode
        else psycopg.connect(database_url)
    )
    # Set search_path post-connect (compatible with pooled endpoints) and commit
    # so a subsequent rollback never resets search_path.
    with conn.cursor() as cur:
        cur.execute(
            psycopg_sql.SQL("SET search_path TO {}, public").format(
                psycopg_sql.Identifier(target_schema)
            )
        )
    conn.commit()
    return conn


def get_after_date(_conn: psycopg.Connection) -> datetime:
    """
    Retrieve the latest activity timestamp from the database.

    Args:
        _conn (psycopg.Connection): Interface to postgres.

    Returns:
        datetime.datetime: UTC
    """
    with _conn.cursor() as cur:
        cur.execute(
            "SELECT MAX(timestamp) FROM activity WHERE timestamp < NOW() AT TIME ZONE 'UTC';"
        )
        row = cur.fetchone()
        after_date = row[0]
        if after_date is None:
            after_date = datetime(1900, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    # Return the after date
    return after_date


def get_existing_activity_ids(_conn: psycopg.Connection) -> set[int]:
    """
    Retrieve all existing ``activity_id`` values from the ``activity`` table.

    Used by the Garmin Connect parser when ``CHECK_DB_FOR_EXISTING`` is enabled
    so files whose ``activity_id`` is already in the database can be skipped
    before decoding.

    Args:
        _conn (psycopg.Connection): Interface to postgres.

    Returns:
        set[int]: Set of existing ``activity_id`` integers.
    """
    with _conn.cursor() as cur:
        cur.execute("SELECT activity_id FROM activity;")
        return {int(row[0]) for row in cur.fetchall() if row[0] is not None}


def get_existing_file_ids(_conn: psycopg.Connection) -> set[FileIdKey]:
    """
    Retrieve all existing ``file_id`` records from the database as normalized
    :data:`FileIdKey` tuples.

    Used by the watch parser when ``CHECK_DB_FOR_EXISTING`` is enabled so a FIT
    file whose ``file_id`` header already exists in the database can be skipped
    immediately after reading its ``file_id`` frame.

    Args:
        _conn (psycopg.Connection): Interface to postgres.

    Returns:
        set[FileIdKey]: Set of normalized ``file_id`` tuples.
    """
    with _conn.cursor() as cur:
        cur.execute(
            "SELECT serial_number, time_created, manufacturer, product, number, type FROM file_id;"
        )
        return {normalize_file_id_key(*row) for row in cur.fetchall()}

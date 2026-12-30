# sync_garmin_personal_api.py
"""Sync activities from the Garmin Connect Personal API into PostgreSQL.

Supports both an initial full backfill (paginating through all activities and
skipping any ``activity_id`` already present in the target schema) and fast
periodic incremental runs (``--stop-on-existing``).

Usage:
    # 1. Dry run (preview activities to load without modifying the DB):
    ./venv/bin/python sync_garmin_personal_api.py --schema <schema> \\
        --api-key-file ~/.config/garmin/connect-personal-api-key -n

    # 2. Initial full backfill (optionally add --out-dir <dir> to keep files):
    ./venv/bin/python sync_garmin_personal_api.py --schema <schema> \\
        --api-key-file ~/.config/garmin/connect-personal-api-key

    # 3. Periodic incremental sync (stops at the first already-loaded activity):
    ./venv/bin/python sync_garmin_personal_api.py --schema <schema> \\
        --api-key-file ~/.config/garmin/connect-personal-api-key --stop-on-existing
"""

from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg
import requests
from dotenv import load_dotenv

from db_insert import insert_activity, insert_table
from helpers import (
    FileIdKey,
    get_conn,
    get_dataframes,
    get_existing_activity_ids,
    get_existing_file_ids,
    get_json_info,
    peek_file_id_key,
)
from timing_log import StageTimer, configure_logging

BASE_URL_GLOBAL = "https://personal.connectapi.garmin.com"
BASE_URL_CN = "https://personal.connectapi.garmin.cn"
DEFAULT_API_KEY_FILE = Path("~/.config/garmin/connect-personal-api-key")

TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
ACTIVITY_LIST_PATH = "/activitylist-service/activities/search/activities"
ACTIVITY_SUMMARY_PATH = "/activity-service/activity/{activity_id}"
ACTIVITY_DOWNLOAD_PATH = "/download-service/files/activity/{activity_id}"


def resolve_api_key(api_key: str | None, api_key_file: Path | None) -> str:
    """Resolve the Personal API key from CLI args, env var, or default key file."""
    raw = ""
    if api_key:
        raw = api_key
    elif api_key_file:
        raw = api_key_file.expanduser().read_text(encoding="utf-8")
    elif os.getenv("GARMIN_PERSONAL_API_KEY"):
        raw = os.environ["GARMIN_PERSONAL_API_KEY"]
    elif DEFAULT_API_KEY_FILE.expanduser().exists():
        raw = DEFAULT_API_KEY_FILE.expanduser().read_text(encoding="utf-8")

    key = raw.strip().strip('"').strip("'")
    if key.lower().startswith("apikey "):
        key = key[7:].strip()
    if not key:
        raise RuntimeError(
            "No Personal API key found. Pass --api-key-file, --api-key, set "
            f"GARMIN_PERSONAL_API_KEY, or create {DEFAULT_API_KEY_FILE}."
        )
    return key


def parse_gmt_second(raw: str | None) -> datetime | None:
    """Parse Garmin Connect ``startTimeGMT`` into a UTC datetime truncated to seconds."""
    if not raw:
        return None
    text = raw.strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0)


def get_existing_session_start_times(conn: psycopg.Connection) -> set[datetime]:
    """Return UTC start_time values (truncated to seconds) already in ``session``."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT date_trunc('second', start_time AT TIME ZONE 'UTC') "
            "FROM session WHERE start_time IS NOT NULL;"
        )
        result: set[datetime] = set()
        for (dt,) in cur.fetchall():
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                result.add(dt.astimezone(timezone.utc).replace(microsecond=0))
        return result


def is_existing_activity(
    activity_stub: dict[str, Any],
    existing_ids: set[int],
    existing_start_times: set[datetime],
) -> bool:
    """Return True if an API activity matches an existing DB activity by ID or startTimeGMT."""
    act_id = int(activity_stub["activityId"])
    if act_id in existing_ids:
        return True
    start_dt = parse_gmt_second(activity_stub.get("startTimeGMT"))
    return start_dt is not None and start_dt in existing_start_times


def format_connect_timestamp(start_time_gmt: str | None) -> str:
    """Convert an ISO timestamp to the repo's filename-safe UTC timestamp."""
    if not start_time_gmt:
        return "1970-01-01T00.00.00+00.00"
    ts = start_time_gmt.strip().replace(" ", "T")
    if "." in ts:
        ts = ts.split(".", 1)[0]
    ts = ts.replace(":", ".")
    if "+" not in ts and not ts.endswith("Z"):
        ts = f"{ts}+00.00"
    return ts


class GarminPersonalClient:
    """Minimal HTTP client for the Garmin Connect Personal API with retry & refresh."""

    def __init__(self, base_url: str, api_key: str, timeout: int = 60) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.session = requests.Session()
        self.token: str | None = None

    def close(self) -> None:
        self.session.close()

    def authenticate(self) -> str:
        """Exchange the Personal API Key for a Bearer token."""
        url = f"{self.base_url}{TOKEN_PATH}"
        resp = self.session.post(
            url,
            headers={"Accept": "*/*", "Authorization": f"ApiKey {self.api_key}"},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            www_auth = resp.headers.get("WWW-Authenticate", "")
            detail = resp.text or (f"WWW-Authenticate: {www_auth}" if www_auth else "(empty body)")
            raise RuntimeError(f"Token exchange failed ({resp.status_code}): {detail}")
        token = resp.text.strip().strip('"')
        if token.startswith("{"):
            payload = resp.json()
            token = payload.get("access_token") or payload.get("token") or token
        self.token = token
        return token

    def _get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        accept: str = "application/json",
        max_retries: int = 4,
    ) -> requests.Response:
        if self.token is None:
            self.authenticate()

        url = f"{self.base_url}{path}"
        refreshed = False
        for attempt in range(max_retries + 1):
            resp = self.session.get(
                url,
                headers={"Authorization": f"Bearer {self.token}", "Accept": accept},
                params=params,
                timeout=self.timeout,
            )
            if resp.status_code == 401 and not refreshed:
                self.authenticate()
                refreshed = True
                continue
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                retry_after = resp.headers.get("Retry-After")
                wait_s = float(retry_after) if retry_after and retry_after.isdigit() else 2**attempt
                print(f"[RETRY] {path} -> HTTP {resp.status_code}, waiting {wait_s:.1f}s...")
                time.sleep(wait_s)
                continue
            return resp
        return resp  # pragma: no cover

    def list_activities(
        self,
        *,
        page_size: int = 100,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Paginate through all activities (newest first)."""
        all_activities: list[dict[str, Any]] = []
        start = 0
        while True:
            batch_limit = page_size
            if limit is not None:
                remaining = limit - len(all_activities)
                if remaining <= 0:
                    break
                batch_limit = min(page_size, remaining)

            resp = self._get(
                ACTIVITY_LIST_PATH,
                params={"start": start, "limit": batch_limit},
            )
            resp.raise_for_status()
            page = resp.json()
            if not isinstance(page, list):
                raise RuntimeError(f"Unexpected activity list type: {type(page).__name__}")
            if not page:
                break
            all_activities.extend(page)
            if len(page) < batch_limit:
                break
            start += len(page)
        return all_activities

    def get_activity_summary(self, activity_id: int) -> dict[str, Any]:
        """Fetch summary/details JSON for a single activity ID."""
        resp = self._get(ACTIVITY_SUMMARY_PATH.format(activity_id=activity_id))
        resp.raise_for_status()
        return resp.json()

    def download_activity_fit(self, activity_id: int) -> tuple[bytes, str] | None:
        """Download and unzip the original activity file, returning (bytes, ext) or None."""
        resp = self._get(
            ACTIVITY_DOWNLOAD_PATH.format(activity_id=activity_id),
            accept="application/zip, application/x-zip-compressed, application/octet-stream",
        )
        if resp.status_code == 404 or not resp.content:
            return None
        resp.raise_for_status()

        raw = resp.content
        buf = io.BytesIO(raw)
        if zipfile.is_zipfile(buf):
            with zipfile.ZipFile(buf) as zf:
                names = zf.namelist()
                if not names:
                    return None
                fit_names = [n for n in names if n.lower().endswith(".fit")]
                target = fit_names[0] if fit_names else names[0]
                ext = Path(target).suffix.lower() or ".fit"
                return zf.read(target), ext
        return raw, ".fit"


def ensure_open_conn(
    conn: psycopg.Connection, schema: str | None
) -> psycopg.Connection:
    """Return ``conn`` if still healthy, otherwise open a fresh connection."""
    if not getattr(conn, "closed", False) and not getattr(conn, "broken", False):
        return conn
    try:
        conn.close()
    except Exception:
        pass
    print("[DB RECONNECT] Connection closed/broken; opening a new PostgreSQL connection...")
    return get_conn(schema=schema)


def load_dataframe_to_postgres(df: pd.DataFrame, table: str, conn: psycopg.Connection) -> bool:
    """Insert a decoded DataFrame into PostgreSQL."""
    if df.empty:
        return True
    if table == "activity":
        insert_activity(df, conn)
        return True
    return insert_table(df, table, conn)


def process_activity(
    client: GarminPersonalClient,
    conn: psycopg.Connection,
    activity_stub: dict[str, Any],
    work_dir: Path,
    existing_file_ids: set[FileIdKey] | None = None,
) -> bool:
    """Download, decode, and insert a single activity. Returns True if inserted.

    Raises:
        Exception: Whatever the download, decode, or insert step raised. The stage
            timer (and its hang watchdog) is always closed before re-raising.
    """
    activity_id = int(activity_stub["activityId"])
    timer = StageTimer(str(activity_id), watch_hangs=True)
    try:
        return _process_activity(
            client, conn, activity_stub, work_dir, timer, existing_file_ids
        )
    except Exception:
        timer.finish("failed")
        raise


def _process_activity(
    client: GarminPersonalClient,
    conn: psycopg.Connection,
    activity_stub: dict[str, Any],
    work_dir: Path,
    timer: StageTimer,
    existing_file_ids: set[FileIdKey] | None = None,
) -> bool:
    """Do the work for :func:`process_activity`; the caller owns the timer's cleanup."""
    activity_id = int(activity_stub["activityId"])

    summary = client.get_activity_summary(activity_id)
    start_gmt = (
        summary.get("summaryDTO", {}).get("startTimeGMT")
        or summary.get("startTimeGMT")
        or activity_stub.get("startTimeGMT")
    )
    ts_prefix = format_connect_timestamp(start_gmt)

    summary_path = work_dir / f"{ts_prefix}_{activity_id}_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    downloaded = client.download_activity_fit(activity_id)
    if downloaded is None:
        print(f"[SKIP] {activity_id}: no original file available (manual or empty).")
        timer.finish("skipped: no file")
        return False

    fit_bytes, ext = downloaded
    if ext != ".fit":
        print(f"[SKIP] {activity_id}: original file is {ext}, not .fit.")
        timer.finish(f"skipped: {ext}")
        return False

    fit_path = work_dir / f"{ts_prefix}_{activity_id}.fit"
    fit_path.write_bytes(fit_bytes)
    timer.lap("api download")

    if existing_file_ids is not None:
        file_key = peek_file_id_key(str(fit_path))
        if file_key is not None and file_key in existing_file_ids:
            print(f"[SKIP] {activity_id}: file_id already exists in database.")
            timer.finish("skipped: file_id already in database")
            return False

    (
        lap_df,
        record_df,
        file_id_df,
        activity_df,
        session_df,
        length_df,
        event_df,
    ) = get_dataframes(str(fit_path), str(activity_id))
    timer.lap("decode total (get_dataframes)")

    json_info = get_json_info(str(summary_path))
    if json_info is None:
        # get_json_info prints the underlying error and returns None.
        raise RuntimeError(f"Could not read summary JSON for activity {activity_id}")
    json_info_df = pd.DataFrame(json_info, index=[0])
    activity_df_fixed = pd.concat([activity_df, json_info_df], axis=1)
    timer.lap("read summary json")

    print(f"Loading activity {activity_id} ({json_info.get('activity_name')}) . . .")
    for table_name, table_df in (
        ("activity", activity_df_fixed),
        ("file_id", file_id_df),
        ("lap", lap_df),
        ("record", record_df),
        ("session", session_df),
        ("length", length_df),
        ("event", event_df),
    ):
        ok = load_dataframe_to_postgres(table_df, table_name, conn)
        if not ok:
            raise RuntimeError(f"Failed inserting {table_name} for activity {activity_id}")
        timer.lap(f"insert {table_name}", rows=len(table_df))

    timer.finish()
    return True


def main() -> int:
    load_dotenv()

    if (
        not os.getenv("REQUESTS_CA_BUNDLE")
        and not os.getenv("SSL_CERT_FILE")
        and os.path.exists("/etc/ssl/certs/ca-certificates.crt")
    ):
        os.environ["REQUESTS_CA_BUNDLE"] = "/etc/ssl/certs/ca-certificates.crt"

    parser = argparse.ArgumentParser(
        description="Sync Garmin Connect Personal API activities into PostgreSQL."
    )
    parser.add_argument(
        "--schema",
        default=None,
        help="Target PostgreSQL schema (overrides SCHEMA env var).",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Garmin Personal API key.",
    )
    parser.add_argument(
        "--api-key-file",
        type=Path,
        default=None,
        help=f"Path to file containing the API key (default fallback: {DEFAULT_API_KEY_FILE}).",
    )
    parser.add_argument(
        "--cn",
        action="store_true",
        help="Use China region endpoint (personal.connectapi.garmin.cn).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help=(
            "Optional directory to keep downloaded .fit and _summary.json files "
            "(uses a temp dir if omitted)."
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Max number of activities to fetch from Garmin Connect (default: all).",
    )
    parser.add_argument(
        "--stop-on-existing",
        action="store_true",
        help=(
            "Stop once an existing activity_id is encountered "
            "(faster for periodic syncs after initial backfill)."
        ),
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help=(
            "Preview which activities would be downloaded and inserted "
            "without modifying the database."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose timing logs.",
    )
    args = parser.parse_args()
    configure_logging(verbose=args.verbose)

    api_key = resolve_api_key(args.api_key, args.api_key_file)
    base_url = BASE_URL_CN if args.cn else BASE_URL_GLOBAL

    conn = get_conn(schema=args.schema)
    client = GarminPersonalClient(base_url, api_key)

    try:
        existing_ids = get_existing_activity_ids(conn)
        existing_start_times = get_existing_session_start_times(conn)
        existing_file_ids = get_existing_file_ids(conn)
        print(
            f"Found {len(existing_ids)} existing activities "
            f"({len(existing_file_ids)} file_ids) in target schema."
        )

        print("Authenticating with Garmin Connect Personal API...")
        client.authenticate()

        print("Fetching activity list from Garmin Connect...")
        activities = client.list_activities(limit=args.limit)
        print(f"Retrieved {len(activities)} activities from Garmin Connect.")

        to_load: list[dict[str, Any]] = []
        for act in activities:
            if is_existing_activity(act, existing_ids, existing_start_times):
                if args.stop_on_existing:
                    break
                continue
            to_load.append(act)

        print(f"New activities to load: {len(to_load)}")

        if args.dry_run:
            for act in to_load:
                print(
                    f"  [WOULD LOAD] {act.get('activityId')}  "
                    f"{act.get('startTimeGMT')}  {act.get('activityName')!r}"
                )
            return 0

        if not to_load:
            print("Database is already up to date.")
            return 0

        # Load oldest-first so progress is chronological if interrupted.
        to_load.reverse()

        inserted = 0
        skipped = 0
        failed = 0

        def _run_in_dir(work_dir: Path) -> None:
            nonlocal conn, inserted, skipped, failed
            work_dir.mkdir(parents=True, exist_ok=True)
            for idx, act in enumerate(to_load, start=1):
                act_id = int(act["activityId"])
                print(f"[{idx}/{len(to_load)}] Processing {act_id} ({act.get('activityName')})...")
                for attempt in range(2):
                    conn = ensure_open_conn(conn, args.schema)
                    try:
                        if process_activity(
                            client, conn, act, work_dir, existing_file_ids=existing_file_ids
                        ):
                            existing_ids.add(act_id)
                            inserted += 1
                        else:
                            skipped += 1
                        break
                    except psycopg.Error as exc:
                        if attempt == 0 and (
                            getattr(conn, "closed", False) or getattr(conn, "broken", False)
                        ):
                            print(
                                f"[DB RECONNECT] Retrying activity {act_id} after DB disconnect: {exc}"
                            )
                            continue
                        failed += 1
                        print(f"[ERROR] Activity {act_id} failed: {exc}")
                        log_file_path = Path(__file__).with_name("errors.txt")
                        with log_file_path.open("a", encoding="utf-8") as log_file:
                            log_file.write(f"\n{act_id} - SKIPPED PERSONAL API ACTIVITY: {exc}")
                        break
                    except Exception as exc:
                        failed += 1
                        print(f"[ERROR] Activity {act_id} failed: {exc}")
                        log_file_path = Path(__file__).with_name("errors.txt")
                        with log_file_path.open("a", encoding="utf-8") as log_file:
                            log_file.write(f"\n{act_id} - SKIPPED PERSONAL API ACTIVITY: {exc}")
                        break

        if args.out_dir is not None:
            _run_in_dir(args.out_dir)
        else:
            with tempfile.TemporaryDirectory(prefix="garmin_sync_") as tmp_dir:
                _run_in_dir(Path(tmp_dir))

        print(f"Done. inserted={inserted}, skipped={skipped}, failed={failed}")
        return 0 if failed == 0 else 1
    finally:
        client.close()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

# probe_garmin_api.py
"""Test script for the Garmin Connect Personal API.

Exchanges a Personal API Key for a short-lived Bearer token, fetches recent
activities, downloads one activity's original .fit file and summary JSON, and
checks compatibility with this repo's ``helpers.get_json_info`` and
``helpers.get_dataframes`` functions.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import zipfile
from getpass import getpass
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from helpers import get_dataframes, get_json_info, is_connect_filename

BASE_URL_GLOBAL = "https://personal.connectapi.garmin.com"
BASE_URL_CN = "https://personal.connectapi.garmin.cn"

DEFAULT_API_KEY_FILE = Path("~/.config/garmin/connect-personal-api-key")

TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
ACTIVITY_LIST_PATH = "/activitylist-service/activities/search/activities"
ACTIVITY_SUMMARY_PATH = "/activity-service/activity/{activity_id}"
ACTIVITY_DOWNLOAD_PATH = "/download-service/files/activity/{activity_id}"


def exchange_api_key(base_url: str, api_key: str, timeout: int = 30) -> str:
    """Exchange a Personal API Key for a short-lived Bearer access token."""
    key = api_key.strip().strip('"').strip("'")
    if key.lower().startswith("apikey "):
        key = key[7:].strip()

    url = f"{base_url}{TOKEN_PATH}"
    resp = requests.post(
        url,
        headers={
            "Accept": "*/*",
            "Authorization": f"ApiKey {key}",
        },
        timeout=timeout,
    )
    if resp.status_code != 200:
        www_auth = resp.headers.get("WWW-Authenticate", "")
        detail = resp.text or (f"WWW-Authenticate: {www_auth}" if www_auth else "(empty body)")
        raise RuntimeError(f"Token exchange failed ({resp.status_code}): {detail}")

    # Response is typically a plain-text JWT/token string, though JSON is handled too.
    token = resp.text.strip().strip('"')
    if token.startswith("{"):
        payload = resp.json()
        token = payload.get("access_token") or payload.get("token") or token
    return token


def fetch_activity_list(
    base_url: str, token: str, start: int = 0, limit: int = 5, timeout: int = 30
) -> list[dict[str, Any]]:
    """Fetch a page of activities from the Personal API."""
    url = f"{base_url}{ACTIVITY_LIST_PATH}"
    resp = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        params={"start": start, "limit": limit},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        raise RuntimeError(f"Unexpected activity list response type: {type(data).__name__}")
    return data


def fetch_activity_summary(
    base_url: str, token: str, activity_id: int | str, timeout: int = 30
) -> dict[str, Any]:
    """Fetch the summary/details JSON for a single activity ID."""
    url = f"{base_url}{ACTIVITY_SUMMARY_PATH.format(activity_id=activity_id)}"
    resp = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def download_activity_fit(
    base_url: str, token: str, activity_id: int | str, timeout: int = 60
) -> tuple[bytes, str]:
    """Download the original activity file and return (fit_bytes, original_ext)."""
    url = f"{base_url}{ACTIVITY_DOWNLOAD_PATH.format(activity_id=activity_id)}"
    resp = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=timeout,
    )
    resp.raise_for_status()

    raw = resp.content
    buf = io.BytesIO(raw)
    if zipfile.is_zipfile(buf):
        with zipfile.ZipFile(buf) as zf:
            names = zf.namelist()
            fit_names = [n for n in names if n.lower().endswith(".fit")]
            target = fit_names[0] if fit_names else names[0]
            ext = Path(target).suffix.lower() or ".fit"
            return zf.read(target), ext

    return raw, ".fit"


def format_connect_timestamp(start_time_gmt: str | None) -> str:
    """Convert an ISO timestamp like '2025-10-06 15:16:53' to filename-safe ISO."""
    if not start_time_gmt:
        return "1970-01-01T00.00.00+00.00"
    # Strip fractional seconds (e.g. '.0') so helpers.extract_date_from_filename_connect()
    # can parse it via replace(".", ":").
    ts = start_time_gmt.strip().replace(" ", "T")
    if "." in ts:
        ts = ts.split(".", 1)[0]
    ts = ts.replace(":", ".")
    if "+" not in ts and not ts.endswith("Z"):
        ts = f"{ts}+00.00"
    return ts


def main() -> int:
    load_dotenv()

    # Use system CA bundle on Linux when venv's certifi lacks local/updated CAs.
    if (
        not os.getenv("REQUESTS_CA_BUNDLE")
        and not os.getenv("SSL_CERT_FILE")
        and os.path.exists("/etc/ssl/certs/ca-certificates.crt")
    ):
        os.environ["REQUESTS_CA_BUNDLE"] = "/etc/ssl/certs/ca-certificates.crt"

    parser = argparse.ArgumentParser(
        description="Test Garmin Connect Personal API auth, activity download, and FIT parsing."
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
        "--limit",
        type=int,
        default=5,
        help="Number of recent activities to list (default: 5).",
    )
    parser.add_argument(
        "--activity-id",
        type=int,
        default=None,
        help="Specific activity ID to download (defaults to the most recent activity).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("tmp_garmin_test"),
        help="Directory to save downloaded test files (default: ./tmp_garmin_test).",
    )
    parser.add_argument(
        "--skip-parse",
        action="store_true",
        help="Skip running helpers.get_dataframes() on the downloaded .fit file.",
    )
    args = parser.parse_args()

    if args.api_key:
        api_key = args.api_key
    elif args.api_key_file:
        api_key = args.api_key_file.expanduser().read_text(encoding="utf-8").strip()
    elif os.getenv("GARMIN_PERSONAL_API_KEY"):
        api_key = os.environ["GARMIN_PERSONAL_API_KEY"]
    elif DEFAULT_API_KEY_FILE.expanduser().exists():
        api_key = DEFAULT_API_KEY_FILE.expanduser().read_text(encoding="utf-8").strip()
    else:
        api_key = getpass("Enter Garmin Personal API Key: ").strip()

    if not api_key:
        print("Error: no API key provided.", file=sys.stderr)
        return 1

    base_url = BASE_URL_CN if args.cn else BASE_URL_GLOBAL

    print(f"1. Exchanging API key at {base_url}{TOKEN_PATH} ...")
    token = exchange_api_key(base_url, api_key)
    print(f"   Got Bearer token ({len(token)} chars).")

    print(f"2. Fetching up to {args.limit} recent activities ...")
    activities = fetch_activity_list(base_url, token, limit=args.limit)
    print(f"   Returned {len(activities)} activities:")
    for act in activities:
        print(
            f"   - id={act.get('activityId')}  "
            f"name={act.get('activityName')!r}  "
            f"startTimeGMT={act.get('startTimeGMT')!r}"
        )

    if not activities and args.activity_id is None:
        print("No activities found to download.")
        return 0

    target_act = activities[0] if args.activity_id is None else {"activityId": args.activity_id}
    activity_id = target_act["activityId"]

    print(f"3. Fetching summary JSON for activity {activity_id} ...")
    summary = fetch_activity_summary(base_url, token, activity_id)
    print(f"   Top-level keys: {sorted(summary.keys())}")

    start_gmt = (
        summary.get("summaryDTO", {}).get("startTimeGMT")
        or summary.get("startTimeGMT")
        or target_act.get("startTimeGMT")
    )
    ts_prefix = format_connect_timestamp(start_gmt)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = args.out_dir / f"{ts_prefix}_{activity_id}_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"   Saved summary JSON -> {summary_path}")

    print(f"4. Downloading original activity file for {activity_id} ...")
    fit_bytes, ext = download_activity_fit(base_url, token, activity_id)
    fit_path = args.out_dir / f"{ts_prefix}_{activity_id}{ext}"
    fit_path.write_bytes(fit_bytes)
    print(f"   Saved {len(fit_bytes)} bytes -> {fit_path}")
    print(f"   Matches is_connect_filename(): {is_connect_filename(str(fit_path))}")

    print("5. Testing helpers.get_json_info() compatibility ...")
    extracted = get_json_info(str(summary_path))
    print(f"   Extracted fields: {extracted}")

    if not args.skip_parse and ext == ".fit":
        print("6. Testing helpers.get_dataframes() on downloaded .fit ...")
        lap_df, record_df, file_id_df, activity_df, session_df, length_df, event_df = (
            get_dataframes(str(fit_path), str(activity_id))
        )
        print(
            "   Decoded rows -> "
            f"activity={len(activity_df)}, session={len(session_df)}, "
            f"lap={len(lap_df)}, record={len(record_df)}, "
            f"file_id={len(file_id_df)}, length={len(length_df)}, event={len(event_df)}"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

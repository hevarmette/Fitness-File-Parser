"""Cloud Run Job script to run `pg_dump -Fc` and upload to GCS `backups/garmin_data.dump`."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from google.cloud import storage

from helpers import resolve_database_url


def main() -> int:
    bucket_name = (os.getenv("FIT_BUCKET") or "").strip()
    if not bucket_name:
        raise RuntimeError("FIT_BUCKET environment variable is required")

    object_name = (os.getenv("BACKUP_OBJECT_NAME") or "backups/garmin_data.dump").strip()
    database_url = resolve_database_url()

    with tempfile.TemporaryDirectory(prefix="pg-dump-") as tmp_dir:
        dump_path = Path(tmp_dir) / "garmin_data.dump"
        proc = subprocess.run(
            ["pg_dump", "-Fc", "--no-owner", "--no-acl", database_url, "-f", str(dump_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.stderr:
            print(proc.stderr, file=sys.stderr, flush=True)
        if proc.returncode != 0:
            raise RuntimeError(f"pg_dump failed with exit code {proc.returncode}")

        client = storage.Client()
        blob = client.bucket(bucket_name).blob(object_name)
        blob.upload_from_filename(str(dump_path))
        size_mb = dump_path.stat().st_size / (1024 * 1024)
        print(f"Uploaded backup ({size_mb:.2f} MiB) to gs://{bucket_name}/{object_name}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

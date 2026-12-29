"""Cloud Run HTTP receiver for Eventarc GCS `object.v1.finalized` events.

When a `.fit` file is uploaded to `gs://<bucket>/uploads/<schema>/<filename>`:
1. Validates the object path (`uploads/<schema>/<name>.fit`) and schema identifier.
2. Downloads the file to an isolated `/tmp` directory (`FIT_DIR`).
3. Runs `parse_fit_watch.py -c --schema <schema>` against Neon (`DATABASE_URL`).
4. On success, moves the GCS object to `processed/<schema>/<filename>`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
WATCH_FIT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2})\.fit$", re.IGNORECASE)
GADGETBRIDGE_FIT_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})T(\d{2})_(\d{2})_(\d{2})(?:[+-]\d{2}_\d{2})?(?:-[^/]+)?\.fit$",
    re.IGNORECASE,
)
REPO_ROOT = Path(__file__).resolve().parent.parent


def normalize_watch_filename(filename: str) -> str:
    """Convert Gadgetbridge ``YYYY-MM-DDTHH_MM_SS-TZ_00-sport.fit`` to ``YYYY-MM-DD-HH-MM-SS.fit``."""
    watch_match = WATCH_FIT_RE.match(filename)
    if watch_match:
        return f"{watch_match.group(1)}.fit"
    gb_match = GADGETBRIDGE_FIT_RE.match(filename)
    if gb_match:
        date_part, hh, mm, ss = gb_match.groups()
        return f"{date_part}-{hh}-{mm}-{ss}.fit"
    return filename


def parse_upload_path(object_name: str) -> tuple[str, str] | None:
    """Return ``(schema, filename)`` for ``uploads/<schema>/<filename>.fit`` or None."""
    parts = [p for p in object_name.lstrip("/").split("/") if p]
    if len(parts) != 3 or parts[0] != "uploads":
        return None
    schema, filename = parts[1], parts[2]
    if not SCHEMA_RE.match(schema):
        return None
    if not filename.lower().endswith(".fit"):
        return None
    return schema, filename


def process_gcs_object(bucket_name: str, object_name: str) -> str:
    """Download, parse, and archive a single uploaded `.fit` file in GCS."""
    parsed = parse_upload_path(object_name)
    if parsed is None:
        return f"ignored: {object_name}"

    schema, filename = parsed
    from google.cloud import storage

    client = storage.Client()
    bucket = client.bucket(bucket_name)
    blob = bucket.blob(object_name)
    if not blob.exists():
        return f"missing: {object_name}"

    target_filename = normalize_watch_filename(filename)

    with tempfile.TemporaryDirectory(prefix="fit-parse-") as tmp_dir:
        local_path = Path(tmp_dir) / target_filename
        blob.download_to_filename(str(local_path))

        env = {**os.environ, "FIT_DIR": tmp_dir}
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "parse_fit_watch.py"), "-c", "--schema", schema],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.stdout:
            print(proc.stdout, flush=True)
        if proc.stderr:
            print(proc.stderr, file=sys.stderr, flush=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"parse_fit_watch.py exited with {proc.returncode} for {object_name}"
            )

    dest_name = f"processed/{schema}/{target_filename}"
    bucket.copy_blob(blob, bucket, dest_name)
    blob.delete()
    return f"processed: {object_name} -> {dest_name}"


class EventarcHandler(BaseHTTPRequestHandler):
    """Minimal HTTP server handling Eventarc CloudEvents and `/health`."""

    def do_GET(self) -> None:
        if self.path == "/health":
            self._respond(HTTPStatus.OK, {"status": "ok"})
            return
        self._respond(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError:
            self._respond(HTTPStatus.BAD_REQUEST, {"error": "invalid json"})
            return

        # Support both structured CloudEvents (`data.bucket`/`data.name`) and direct GCS payload.
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        bucket_name = (data.get("bucket") or "").strip()
        object_name = (data.get("name") or "").strip()
        if not bucket_name or not object_name:
            self._respond(HTTPStatus.BAD_REQUEST, {"error": "missing bucket or object name"})
            return

        try:
            result = process_gcs_object(bucket_name, object_name)
        except Exception as exc:
            print(f"Error processing gs://{bucket_name}/{object_name}: {exc}", file=sys.stderr, flush=True)
            self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        self._respond(HTTPStatus.OK, {"result": result})

    def _respond(self, status: HTTPStatus, body: dict[str, str]) -> None:
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), EventarcHandler)
    print(f"fit-parser listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()

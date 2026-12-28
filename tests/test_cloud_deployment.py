"""Unit tests for cloud deployment hardening and migration utilities."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from helpers import connect_kwargs_for_url, get_conn, resolve_database_url
from parse_fit_watch import reverse_geocode
from run_migrations import EXPECTED_FK_INDEXES, main, parse_compare_schemas, redact_url


def test_resolve_database_url_prefers_database_url_then_db_ui_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("helpers.load_dotenv", lambda: False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@ep-neon.aws.neon.tech/neondb")
    monkeypatch.setenv("DB_UI_LOCAL", "postgresql://postgres:pw@localhost:5432/garmin_data")
    assert resolve_database_url() == "postgresql://user:pw@ep-neon.aws.neon.tech/neondb"

    monkeypatch.delenv("DATABASE_URL")
    assert resolve_database_url() == "postgresql://postgres:pw@localhost:5432/garmin_data"

    monkeypatch.delenv("DB_UI_LOCAL")
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        resolve_database_url()


def test_connect_kwargs_for_url_tls_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DB_SSL", raising=False)
    assert connect_kwargs_for_url("postgresql://u:p@localhost:5432/db") == {}
    assert connect_kwargs_for_url("postgresql://u:p@127.0.0.1:5432/db") == {}
    assert connect_kwargs_for_url("postgresql://u:p@ep-cool.us-east-1.aws.neon.tech/neondb") == {
        "sslmode": "require"
    }
    assert (
        connect_kwargs_for_url(
            "postgresql://u:p@ep-cool.us-east-1.aws.neon.tech/neondb?sslmode=verify-full"
        )
        == {}
    )

    monkeypatch.setenv("DB_SSL", "false")
    assert connect_kwargs_for_url("postgresql://u:p@ep-cool.us-east-1.aws.neon.tech/neondb") == {}


def test_get_conn_sets_search_path_post_connect_and_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("helpers.load_dotenv", lambda: False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@ep-cool.us-east-1.aws.neon.tech/neondb")
    monkeypatch.setenv("SCHEMA", "act")
    monkeypatch.delenv("DB_SSL", raising=False)

    mock_cur = MagicMock()
    mock_conn = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch("helpers.psycopg.connect", return_value=mock_conn) as mock_connect:
        conn = get_conn(schema="student_1")

    assert conn is mock_conn
    mock_connect.assert_called_once_with(
        "postgresql://u:p@ep-cool.us-east-1.aws.neon.tech/neondb",
        sslmode="require",
    )
    mock_cur.execute.assert_called_once()
    executed_sql = mock_cur.execute.call_args.args[0].as_string(None)
    assert "SET search_path TO" in executed_sql
    assert "student_1" in executed_sql
    assert "public" in executed_sql
    mock_conn.commit.assert_called_once()


def test_reverse_geocode_uses_configurable_user_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOMINATIM_USER_AGENT", "CustomAgent/2.0 (https://calendar.example.com)")
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"address": {"city": "Austin", "county": "Travis"}}

    with patch("requests.get", return_value=mock_resp) as mock_get, patch("time.sleep"):
        city, county = reverse_geocode(30.2672, -97.7431)

    assert (city, county) == ("Austin", "Travis")
    assert (
        mock_get.call_args.kwargs["headers"]["User-Agent"]
        == "CustomAgent/2.0 (https://calendar.example.com)"
    )


def test_parse_compare_schemas_and_redact_url() -> None:
    assert parse_compare_schemas("student1, act , student2, student1, ", "act") == [
        "student1",
        "student2",
    ]
    assert (
        redact_url("postgresql://neondb_owner:supersecret@ep-pooler.neon.tech:5432/neondb")
        == "postgresql://neondb_owner:***@ep-pooler.neon.tech:5432/neondb"
    )


def test_migration_sql_files_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    schema_sql = (repo_root / "schema_garmin_data.sql").read_text(encoding="utf-8")
    ext_sql = (repo_root / "migrations" / "001_extensions.sql").read_text(encoding="utf-8")
    idx_sql = (repo_root / "migrations" / "002_fk_indexes.sql").read_text(encoding="utf-8")
    roles_sql = (repo_root / "migrations" / "003_roles_and_grants.sql").read_text(
        encoding="utf-8"
    )

    assert "CREATE EXTENSION IF NOT EXISTS pg_trgm" in ext_sql
    assert "calendar_app" in schema_sql
    assert "fit_parser" in schema_sql
    for idx_name in EXPECTED_FK_INDEXES:
        assert idx_name in idx_sql
        assert idx_name in schema_sql
    assert "calendar_app" in roles_sql
    assert "fit_parser" in roles_sql

    monkeypatch.setattr("run_migrations.load_dotenv", lambda: False)
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://neondb_owner:secret123@ep-test-pooler.us-east-1.aws.neon.tech/neondb",
    )
    exit_code = main(["--dry-run", "--init-schema", "--schema", "act", "--compare-schemas", "s1"])
    assert exit_code == 0
    captured = capsys.readouterr().out
    assert "secret123" not in captured
    assert "migrations/001_extensions.sql" in captured
    assert "schema_garmin_data.sql" in captured
    assert "migrations/002_fk_indexes.sql" in captured
    assert "migrations/003_roles_and_grants.sql" in captured

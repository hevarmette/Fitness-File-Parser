#!/usr/bin/env python3
"""Run Neon/PostgreSQL schema initialization, migrations, role setup, and checks.

Usage examples:
    python3 run_migrations.py --dry-run
    python3 run_migrations.py --schema act --compare-schemas student1,student2
    python3 run_migrations.py --init-schema --schema act
    python3 run_migrations.py --verify-only --schema act
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlparse

import psycopg
from dotenv import load_dotenv
from psycopg import sql as psycopg_sql

from helpers import connect_kwargs_for_url, resolve_database_url

REPO_ROOT = Path(__file__).resolve().parent
MIGRATIONS_DIR = REPO_ROOT / "migrations"
SCHEMA_SQL_PATH = REPO_ROOT / "schema_garmin_data.sql"

EXPECTED_FK_INDEXES: tuple[str, ...] = (
    "idx_record_activity_ts",
    "idx_lap_activity",
    "idx_session_activity",
    "idx_event_activity",
    "idx_length_activity",
    "idx_file_id_activity",
)


def parse_compare_schemas(raw: str | None, primary_schema: str) -> list[str]:
    """Parse a comma-separated schema list, removing blanks, duplicates, and primary."""
    if not raw:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned or cleaned == primary_schema or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    return result


def redact_url(database_url: str) -> str:
    """Return a display-safe connection string with password removed."""
    parsed = urlparse(database_url)
    host = parsed.hostname or "<unknown-host>"
    port = f":{parsed.port}" if parsed.port else ""
    db_name = parsed.path or ""
    user = f"{parsed.username}:***@" if parsed.username else ""
    scheme = parsed.scheme or "postgresql"
    return f"{scheme}://{user}{host}{port}{db_name}"


def set_search_path(conn: psycopg.Connection, schema: str) -> None:
    """Point the connection's search_path at ``schema, public``."""
    with conn.cursor() as cur:
        cur.execute(
            psycopg_sql.SQL("SET search_path TO {}, public").format(
                psycopg_sql.Identifier(schema)
            )
        )


def execute_sql_file(conn: psycopg.Connection, path: Path) -> None:
    """Execute a SQL migration file inside the active connection."""
    sql_text = path.read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute(sql_text)


def apply_role_passwords(
    conn: psycopg.Connection,
    calendar_app_password: str | None,
    fit_parser_password: str | None,
) -> list[str]:
    """Set passwords for roles when provided via environment variables."""
    updated: list[str] = []
    role_passwords = (
        ("calendar_app", calendar_app_password),
        ("fit_parser", fit_parser_password),
    )
    with conn.cursor() as cur:
        for role_name, password in role_passwords:
            if password:
                cur.execute(
                    psycopg_sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(
                        psycopg_sql.Identifier(role_name),
                        psycopg_sql.Literal(password),
                    )
                )
                updated.append(role_name)
    return updated


def _has_table_priv(
    cur: psycopg.Cursor[object],
    role_name: str,
    qualified_table: str,
    privilege: str,
) -> bool:
    """Return True if ``role_name`` holds ``privilege`` on ``qualified_table``."""
    cur.execute(
        "SELECT has_table_privilege(%s, %s, %s)",
        (role_name, qualified_table, privilege),
    )
    row = cur.fetchone()
    return bool(row and row[0])


def verify_database(
    conn: psycopg.Connection,
    primary_schema: str,
    compare_schemas: Sequence[str],
) -> list[str]:
    """Verify pg_trgm, FK indexes, roles, and least-privilege permissions."""
    errors: list[str] = []
    all_schemas = [primary_schema, *compare_schemas]

    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
        if cur.fetchone() is None:
            errors.append("Extension 'pg_trgm' is not installed.")

        for schema in all_schemas:
            cur.execute(
                """
                SELECT indexname
                FROM pg_indexes
                WHERE schemaname = %s
                """,
                (schema,),
            )
            found_indexes = {row[0] for row in cur.fetchall()}
            missing = [idx for idx in EXPECTED_FK_INDEXES if idx not in found_indexes]
            if missing:
                errors.append(
                    f"Schema '{schema}' is missing FK index(es): {', '.join(missing)}"
                )

        for role_name in ("calendar_app", "fit_parser"):
            cur.execute(
                "SELECT rolcanlogin, rolinherit FROM pg_roles WHERE rolname = %s",
                (role_name,),
            )
            row = cur.fetchone()
            if row is None or not row[0]:
                errors.append(f"Role '{role_name}' does not exist with LOGIN.")
            elif role_name == "calendar_app" and row[1]:
                errors.append("Role 'calendar_app' must be NOINHERIT for per-schema isolation.")

        cur.execute("SELECT to_regclass('public.user_schemas')")
        if cur.fetchone() == (None,):
            errors.append('Control table "public.user_schemas" does not exist.')
        elif not _has_table_priv(cur, "calendar_app", "public.user_schemas", "SELECT"):
            errors.append("calendar_app lacks SELECT privilege on public.user_schemas.")

        # Privilege checks on the activity table if present.
        for schema in all_schemas:
            cur.execute(
                """
                SELECT to_regclass(%s)
                """,
                (f'"{schema}".activity',),
            )
            reg_row = cur.fetchone()
            if reg_row is None or reg_row[0] is None:
                errors.append(f'Table "{schema}".activity does not exist.')
                continue

            qualified = f'"{schema}".activity'
            role_name = f"calendar_app_{schema}"

            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role_name,))
            if cur.fetchone() is None:
                errors.append(f"Per-schema role '{role_name}' does not exist.")
                continue

            cur.execute("SELECT pg_has_role('calendar_app', %s, 'MEMBER')", (role_name,))
            member_row = cur.fetchone()
            if not member_row or not member_row[0]:
                errors.append(f"Role 'calendar_app' is not a member of '{role_name}'.")

            if _has_table_priv(cur, "calendar_app", qualified, "SELECT") or _has_table_priv(
                cur, "calendar_app", qualified, "INSERT"
            ):
                errors.append(
                    f"calendar_app still has direct privileges on '{schema}'.activity "
                    "(expected NOINHERIT + SET LOCAL ROLE only)."
                )

            for target_schema in all_schemas:
                target_qualified = f'"{target_schema}".activity'
                cur.execute(
                    """
                    SELECT
                        has_table_privilege(%s, %s, 'SELECT'),
                        has_table_privilege(%s, %s, 'INSERT'),
                        has_table_privilege(%s, %s, 'UPDATE'),
                        has_table_privilege(%s, %s, 'DELETE')
                    """,
                    (
                        role_name,
                        target_qualified,
                        role_name,
                        target_qualified,
                        role_name,
                        target_qualified,
                        role_name,
                        target_qualified,
                    ),
                )
                r_sel, r_ins, r_upd, r_del = cur.fetchone() or (False, False, False, False)
                if target_schema == schema:
                    if not (r_sel and r_ins and r_upd and r_del):
                        errors.append(
                            f"Role '{role_name}' lacks full read/write privileges on '{target_schema}'."
                        )
                else:
                    if not r_sel:
                        errors.append(
                            f"Role '{role_name}' lacks SELECT privilege on comparison schema '{target_schema}'."
                        )
                    if r_ins or r_upd or r_del:
                        errors.append(
                            f"Role '{role_name}' has write privileges on read-only schema '{target_schema}'."
                        )

            cur.execute(
                """
                SELECT
                    has_table_privilege('fit_parser', %s, 'SELECT'),
                    has_table_privilege('fit_parser', %s, 'INSERT')
                """,
                (qualified, qualified),
            )
            fit_sel, fit_ins = cur.fetchone() or (False, False)
            if not (fit_sel and fit_ins):
                errors.append(f"fit_parser lacks SELECT/INSERT privileges on schema '{schema}'.")

    return errors


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Initialize schemas and run SQL migrations against Neon/PostgreSQL."
    )
    parser.add_argument(
        "--schema",
        default=None,
        help="Primary schema name (overrides SCHEMA env var; default: public).",
    )
    parser.add_argument(
        "--compare-schemas",
        default=None,
        help="Comma-separated read-only comparison/student schemas "
        "(overrides COMPARE_SCHEMAS / DB_COMPARE_SCHEMAS env vars).",
    )
    parser.add_argument(
        "--init-schema",
        action="store_true",
        help="Execute schema_garmin_data.sql on the target schemas before indexes/grants.",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Only verify extensions, indexes, roles, and privileges without mutating.",
    )
    parser.add_argument(
        "--register-user",
        action="append",
        nargs=2,
        metavar=("EMAIL", "SCHEMA"),
        default=[],
        help="Upsert an email -> primary_schema mapping in public.user_schemas (repeatable).",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Print the migration plan with redacted credentials without connecting.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv()
    args = build_arg_parser().parse_args(argv)

    database_url = resolve_database_url()
    primary_schema = (args.schema or os.getenv("SCHEMA") or "public").strip()
    compare_raw = (
        args.compare_schemas
        if args.compare_schemas is not None
        else (os.getenv("COMPARE_SCHEMAS") or os.getenv("DB_COMPARE_SCHEMAS") or "")
    )
    compare_schemas = parse_compare_schemas(compare_raw, primary_schema)
    all_schemas = [primary_schema, *compare_schemas]

    cal_password = (os.getenv("CALENDAR_APP_PASSWORD") or "").strip() or None
    fit_password = (os.getenv("FIT_PARSER_PASSWORD") or "").strip() or None

    parsed_host = (urlparse(database_url).hostname or "").lower()
    is_pooler = "-pooler" in parsed_host

    print(f"Target database: {redact_url(database_url)}")
    print(f"Primary schema:  {primary_schema}")
    print(f"Compare schemas: {', '.join(compare_schemas) if compare_schemas else '(none)'}")
    if is_pooler:
        print(
            "[WARNING] Connection hostname contains '-pooler'. Neon's direct (non-pooled) "
            "endpoint is recommended for DDL and migrations."
        )

    if args.dry_run:
        print("\n[DRY RUN] Planned steps:")
        if args.verify_only:
            print("  1. Verify extensions, FK indexes, roles, and privileges")
            return 0
        print("  1. migrations/001_extensions.sql")
        if args.init_schema:
            print(f"  2. schema_garmin_data.sql on schema(s): {', '.join(all_schemas)}")
        print(f"  3. migrations/002_fk_indexes.sql on schema(s): {', '.join(all_schemas)}")
        print("  4. migrations/003_roles_and_grants.sql")
        print("  5. migrations/004_user_schemas.sql")
        if args.register_user:
            regs = ", ".join(f"{e.strip().lower()} -> {s.strip().lower()}" for e, s in args.register_user)
            print(f"     Register user(s): {regs}")
        pw_targets = [
            name
            for name, pw in (("calendar_app", cal_password), ("fit_parser", fit_password))
            if pw
        ]
        print(
            "  6. Update role password(s): "
            + (", ".join(pw_targets) if pw_targets else "(none — env vars unset)")
        )
        print("  7. Verify extensions, FK indexes, roles, and privileges")
        return 0

    connect_kwargs = connect_kwargs_for_url(database_url)
    sslmode = connect_kwargs.get("sslmode")
    conn = (
        psycopg.connect(database_url, sslmode=sslmode)
        if sslmode
        else psycopg.connect(database_url)
    )
    with conn:
        if not args.verify_only:
            execute_sql_file(conn, MIGRATIONS_DIR / "001_extensions.sql")

            if args.init_schema:
                for schema in all_schemas:
                    with conn.cursor() as cur:
                        cur.execute(
                            psycopg_sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(
                                psycopg_sql.Identifier(schema)
                            )
                        )
                    set_search_path(conn, schema)
                    execute_sql_file(conn, SCHEMA_SQL_PATH)

            for schema in all_schemas:
                set_search_path(conn, schema)
                execute_sql_file(conn, MIGRATIONS_DIR / "002_fk_indexes.sql")

            set_search_path(conn, primary_schema)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.primary_schema', %s, true)",
                    (primary_schema,),
                )
                cur.execute(
                    "SELECT set_config('app.compare_schemas', %s, true)",
                    (",".join(compare_schemas),),
                )
            execute_sql_file(conn, MIGRATIONS_DIR / "003_roles_and_grants.sql")

            if args.register_user:
                execute_sql_file(conn, MIGRATIONS_DIR / "004_user_schemas.sql")
                with conn.cursor() as cur:
                    for raw_email, raw_schema in args.register_user:
                        email = raw_email.strip().lower()
                        user_schema = raw_schema.strip().lower()
                        cur.execute(
                            """
                            INSERT INTO public.user_schemas (email, primary_schema)
                            VALUES (%s, %s)
                            ON CONFLICT (email) DO UPDATE SET primary_schema = EXCLUDED.primary_schema
                            """,
                            (email, user_schema),
                        )
                        print(f"Registered user mapping: {email} -> {user_schema}")

            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.primary_schema', %s, true)",
                    (primary_schema,),
                )
                cur.execute(
                    "SELECT set_config('app.compare_schemas', %s, true)",
                    (",".join(compare_schemas),),
                )
            execute_sql_file(conn, MIGRATIONS_DIR / "004_user_schemas.sql")

            updated_roles = apply_role_passwords(conn, cal_password, fit_password)
            conn.commit()
            if updated_roles:
                print(f"Updated password(s) for role(s): {', '.join(updated_roles)}")
            else:
                print(
                    "[NOTE] CALENDAR_APP_PASSWORD / FIT_PARSER_PASSWORD not set; "
                    "remember to set role passwords with ALTER ROLE before connecting."
                )

        errors = verify_database(conn, primary_schema, compare_schemas)
        if errors:
            print("\n[VERIFICATION FAILED]")
            for err in errors:
                print(f"  - {err}")
            return 1

    print("\n[OK] All migration and permission verification checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

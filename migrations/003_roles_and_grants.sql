-- Migration 003: Least-privilege roles (`calendar_app` and `fit_parser`) and schema grants.
--
-- Standalone psql usage:
--   PGOPTIONS="-c search_path=<primary_schema>,public" \
--     psql "$DATABASE_URL" -v ON_ERROR_STOP=1 \
--     -c "SET app.primary_schema = '<primary_schema>';" \
--     -c "SET app.compare_schemas = '<student_schema_1>,<student_schema_2>';" \
--     -f migrations/003_roles_and_grants.sql
--
-- Or run via `python3 run_migrations.py`.
-- Set passwords separately (never commit credentials):
--   ALTER ROLE calendar_app WITH PASSWORD '<strong-random-password>';
--   ALTER ROLE fit_parser   WITH PASSWORD '<strong-random-password>';

DO $$
DECLARE
    primary_schema text := COALESCE(NULLIF(BTRIM(current_setting('app.primary_schema', true)), ''), current_schema());
    compare_csv    text := COALESCE(current_setting('app.compare_schemas', true), '');
    student_schema text;
BEGIN
    IF primary_schema IS NULL THEN
        RAISE EXCEPTION 'primary_schema is NULL; set app.primary_schema or search_path before running 003_roles_and_grants.sql';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'calendar_app') THEN
        CREATE ROLE calendar_app WITH LOGIN;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fit_parser') THEN
        CREATE ROLE fit_parser WITH LOGIN;
    END IF;

    GRANT USAGE ON SCHEMA public TO calendar_app, fit_parser;

    -- Primary schema: calendar_app gets full read/write; fit_parser gets ingestion privileges.
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO calendar_app', primary_schema);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO calendar_app', primary_schema);
    EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO calendar_app', primary_schema);
    EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO calendar_app', primary_schema);
    EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT USAGE, SELECT ON SEQUENCES TO calendar_app', primary_schema);

    EXECUTE format('GRANT USAGE ON SCHEMA %I TO fit_parser', primary_schema);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA %I TO fit_parser', primary_schema);
    EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO fit_parser', primary_schema);
    EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT, INSERT, UPDATE ON TABLES TO fit_parser', primary_schema);
    EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT USAGE, SELECT ON SEQUENCES TO fit_parser', primary_schema);

    -- Comparison/student schemas: calendar_app is strictly read-only; fit_parser can ingest.
    FOR student_schema IN
        SELECT DISTINCT BTRIM(part)
        FROM unnest(string_to_array(compare_csv, ',')) AS part
        WHERE BTRIM(part) <> '' AND BTRIM(part) <> primary_schema
    LOOP
        EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA %I FROM calendar_app', student_schema);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLES FROM calendar_app', student_schema);
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO calendar_app', student_schema);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO calendar_app', student_schema);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO calendar_app', student_schema);

        EXECUTE format('GRANT USAGE ON SCHEMA %I TO fit_parser', student_schema);
        EXECUTE format('GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA %I TO fit_parser', student_schema);
        EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO fit_parser', student_schema);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT, INSERT, UPDATE ON TABLES TO fit_parser', student_schema);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT USAGE, SELECT ON SEQUENCES TO fit_parser', student_schema);
    END LOOP;
END
$$;

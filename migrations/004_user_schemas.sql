-- Migration 004: Multi-user schema control table (`public.user_schemas`) and
-- per-schema `NOLOGIN` roles (`calendar_app_<schema>`) with `NOINHERIT` isolation.
--
-- How it works:
--   1. `public.user_schemas` maps each authenticated user email (lowercase) to
--      their primary read/write schema (`primary_schema`).
--   2. `calendar_app` is altered to `NOINHERIT` and has direct privileges on
--      data schemas revoked; it only has `SELECT` on `public.user_schemas` and
--      membership in each `calendar_app_<schema>` role.
--   3. Each schema gets a `NOLOGIN` role `calendar_app_<schema>` with:
--        - RW on its own `<schema>`
--        - RO (`SELECT` only) on every other registered schema
--      The app server runs each request in a transaction with
--      `SET LOCAL ROLE calendar_app_<primary_schema>`, so Postgres itself
--      enforces that a user cannot write to another user's schema.

CREATE TABLE IF NOT EXISTS public.user_schemas (
    email          text PRIMARY KEY,
    primary_schema text NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);

DO $$
DECLARE
    primary_schema text := COALESCE(NULLIF(BTRIM(current_setting('app.primary_schema', true)), ''), '');
    compare_csv    text := COALESCE(current_setting('app.compare_schemas', true), '');
    all_schemas    text[];
    s              text;
    other_s        text;
    role_name      text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'calendar_app') THEN
        CREATE ROLE calendar_app WITH LOGIN NOINHERIT;
    ELSE
        ALTER ROLE calendar_app NOINHERIT;
    END IF;

    GRANT USAGE ON SCHEMA public TO calendar_app;
    GRANT SELECT ON TABLE public.user_schemas TO calendar_app;

    -- Collect all known schemas from `public.user_schemas` plus app.* settings.
    SELECT ARRAY(
        SELECT DISTINCT elem
        FROM (
            SELECT LOWER(BTRIM(us.primary_schema)) AS elem
            FROM public.user_schemas AS us
            UNION ALL
            SELECT LOWER(BTRIM(primary_schema)) AS elem
            WHERE primary_schema <> ''
            UNION ALL
            SELECT LOWER(BTRIM(part)) AS elem
            FROM unnest(string_to_array(compare_csv, ',')) AS part
            WHERE BTRIM(part) <> ''
        ) AS combined
        WHERE elem <> '' AND elem ~ '^[a-z_][a-z0-9_]*$'
        ORDER BY elem
    ) INTO all_schemas;

    FOREACH s IN ARRAY all_schemas
    LOOP
        role_name := 'calendar_app_' || s;

        -- Revoke direct data-schema privileges from `calendar_app` so `NOINHERIT`
        -- + `SET LOCAL ROLE` is the sole path to data access.
        EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA %I FROM calendar_app', s);
        EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA %I FROM calendar_app', s);
        EXECUTE format('REVOKE USAGE ON SCHEMA %I FROM calendar_app', s);

        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN', role_name);
        END IF;

        EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', role_name);
        EXECUTE format('GRANT SELECT ON TABLE public.user_schemas TO %I', role_name);
        EXECUTE format('GRANT %I TO calendar_app', role_name);

        -- RW on its own schema.
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', s, role_name);
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I', s, role_name);
        EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', s, role_name);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', s, role_name);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT USAGE, SELECT ON SEQUENCES TO %I', s, role_name);

        -- RO on all other schemas.
        FOREACH other_s IN ARRAY all_schemas
        LOOP
            IF other_s <> s THEN
                EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA %I FROM %I', other_s, role_name);
                EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA %I FROM %I', other_s, role_name);
                EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLES FROM %I', other_s, role_name);
                EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', other_s, role_name);
                EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO %I', other_s, role_name);
                EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO %I', other_s, role_name);
            END IF;
        END LOOP;
    END LOOP;
END
$$;

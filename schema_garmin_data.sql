-- Fresh schema deployment file for Activity Calendar / Fitness-File-Parser.
-- Assumes the target schema already exists and is first on `search_path`:
--
--   PGOPTIONS="-c search_path=<schema>,public" \
--     psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f schema_garmin_data.sql
--
-- Or run via:
--   python3 run_migrations.py --init-schema --schema <schema>
--
-- After running, set passwords for the newly created roles (or pass
-- CALENDAR_APP_PASSWORD / FIT_PARSER_PASSWORD to run_migrations.py):
--   ALTER ROLE calendar_app WITH PASSWORD '<strong-random-password>';
--   ALTER ROLE fit_parser   WITH PASSWORD '<strong-random-password>';
--
-- Note: For read-only comparison/student schemas, apply
-- `migrations/003_roles_and_grants.sql` (or `run_migrations.py`) so
-- `calendar_app` is restricted to SELECT-only on those schemas.

-- Required in public by Activity Calendar fuzzy search & similar activities.
CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

-- Create tables with default values from sequences
CREATE TABLE IF NOT EXISTS activity (
    --activity_id bigint DEFAULT nextval('lap_lap_id_seq'::regclass) NOT NULL,
    activity_id bigserial NOT NULL,
    "timestamp" timestamp with time zone,
    adjusted_distance real,
    adjusted_duration real,
    workout_feel smallint,
    effort smallint,
    category char(15),
    activity_name text,
    description text,
    total_timer_time real,
    local_timestamp timestamp without time zone,
    num_sessions integer,
    type character varying(50),
    event character varying(50),
    event_type character varying(50),
    event_group smallint,
    PRIMARY KEY (activity_id)
);

CREATE TABLE IF NOT EXISTS file_id (
    --file_id integer DEFAULT nextval('record_record_id_seq'::regclass) NOT NULL,
    file_id serial NOT NULL,
    activity_id bigint NOT NULL,
    serial_number bigint,
    time_created timestamp with time zone,
    manufacturer character varying(50),
    number real,
    type character varying(50),
    product character varying(50),
    PRIMARY KEY (file_id),
    CONSTRAINT fk_file_id_activity FOREIGN KEY (activity_id) REFERENCES activity(activity_id)
);

CREATE TABLE IF NOT EXISTS lap (
    --lap_id integer DEFAULT nextval('lap_lap_id_seq'::regclass) NOT NULL,
    lap_id serial NOT NULL,
    activity_id bigint NOT NULL,
    start_time timestamp with time zone,
    number smallint,
    total_distance real,
    total_timer_time real,
    total_ascent smallint,
    total_descent smallint,
    avg_vertical_oscillation real,
    avg_stance_time real,
    avg_vertical_ratio real,
    avg_stance_time_balance real,
    avg_step_length real,
    avg_running_cadence smallint,
    max_heart_rate smallint,
    avg_heart_rate smallint,
    intensity VARCHAR(20),
    avg_power smallint,
    max_power smallint,
    normalized_power smallint,
    PRIMARY KEY (lap_id),
    CONSTRAINT fk_lap_activity FOREIGN KEY (activity_id) REFERENCES activity(activity_id)
);

CREATE TABLE IF NOT EXISTS record (
    --record_id bigint DEFAULT nextval('record_record_id_seq'::regclass) NOT NULL,
    record_id bigserial NOT NULL,
    activity_id bigint NOT NULL,
    latitude double precision,
    longitude double precision,
    lap smallint,
    altitude real,
    "timestamp" timestamp with time zone,
    heart_rate smallint,
    cadence smallint,
    fractional_cadence DECIMAL(1,1),
    enhanced_speed real,
    distance real,
    PRIMARY KEY (record_id),
    CONSTRAINT fk_record_activity FOREIGN KEY (activity_id) REFERENCES activity(activity_id)
);

CREATE TABLE IF NOT EXISTS session (
    --session_id integer DEFAULT nextval('session_session_id_seq'::regclass) NOT NULL,
    session_id serial NOT NULL,
    activity_id bigint NOT NULL,
    "timestamp" timestamp with time zone,
    start_time timestamp with time zone,
    start_position_lat float,
    start_position_long float,
    total_elapsed_time real,
    total_timer_time real,
    total_distance real,
    total_strokes real,
    nec_lat float,
    nec_long float,
    swc_lat float,
    swc_long float,
    message_index integer,
    total_calories smallint,
    total_fat_calories real,
    enhanced_avg_speed real,
    avg_speed real,
    enhanced_max_speed real,
    max_speed real,
    avg_power smallint,
    max_power real,
    total_ascent smallint,
    total_descent smallint,
    first_lap_index smallint,
    num_laps smallint,
    event character varying(50),
    event_type character varying(50),
    sport character varying(50),
    sub_sport character varying(50),
    avg_heart_rate smallint,
    max_heart_rate smallint,
    avg_cadence smallint,
    max_cadence smallint,
    total_training_effect real,
    event_group smallint,
    trigger character varying(50),
    pool_length smallint,
    pool_length_unit character varying(20),
    PRIMARY KEY (session_id),
    CONSTRAINT fk_session_activity FOREIGN KEY (activity_id) REFERENCES activity(activity_id)
);

CREATE TABLE IF NOT EXISTS length (
    --length_id integer DEFAULT nextval('length_length_id_seq'::regclass) NOT NULL,
    length_id serial NOT NULL,
    activity_id bigint NOT NULL,
    "timestamp" timestamp with time zone,
    start_time timestamp with time zone,
    message_index smallint,
    total_timer_time real,
    total_strokes smallint,
    avg_speed real,
    swim_stroke varchar(15),
    length_type varchar(15),
    PRIMARY KEY (length_id),
    CONSTRAINT fk_length_activity FOREIGN KEY (activity_id) REFERENCES activity(activity_id)
);

CREATE TABLE IF NOT EXISTS event (
    event_id serial NOT NULL,
    activity_id bigint NOT NULL,
    "timestamp" timestamp with time zone,
    event character varying(50),
    event_type character varying(50),
    data character varying(50),
    event_group smallint,
    PRIMARY KEY (event_id),
    CONSTRAINT fk_event_activity FOREIGN KEY (activity_id) REFERENCES activity(activity_id)
);

CREATE TABLE IF NOT EXISTS workout (
    workout_id serial NOT NULL,
    name varchar(50) NOT NULL,
    sport varchar(20) NOT NULL,
    description text,
    definition jsonb NOT NULL,
    scheduled_date DATE,
    created_at timestamp with time zone NOT NULL DEFAULT NOW(),
    updated_at timestamp with time zone NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workout_id)
);

-- Foreign-key indexes for query performance and reduced Neon compute usage.
CREATE INDEX IF NOT EXISTS idx_record_activity_ts ON record (activity_id, "timestamp");
CREATE INDEX IF NOT EXISTS idx_lap_activity ON lap (activity_id);
CREATE INDEX IF NOT EXISTS idx_session_activity ON session (activity_id);
CREATE INDEX IF NOT EXISTS idx_event_activity ON event (activity_id);
CREATE INDEX IF NOT EXISTS idx_length_activity ON length (activity_id);
CREATE INDEX IF NOT EXISTS idx_file_id_activity ON file_id (activity_id);

-- Least-privilege application & parser roles for the active search_path schema.
DO $$
DECLARE
    target_schema text := current_schema();
BEGIN
    IF target_schema IS NULL THEN
        RAISE EXCEPTION 'current_schema() is NULL; set search_path to the target schema before running schema_garmin_data.sql';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'calendar_app') THEN
        CREATE ROLE calendar_app WITH LOGIN;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fit_parser') THEN
        CREATE ROLE fit_parser WITH LOGIN;
    END IF;

    -- Allow accessing pg_trgm functions installed in public.
    GRANT USAGE ON SCHEMA public TO calendar_app, fit_parser;

    -- calendar_app: full read/write on the primary schema initialized here.
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO calendar_app', target_schema);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO calendar_app', target_schema);
    EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO calendar_app', target_schema);
    EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO calendar_app', target_schema);
    EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT USAGE, SELECT ON SEQUENCES TO calendar_app', target_schema);

    -- fit_parser: ingestion privileges (SELECT, INSERT, UPDATE + sequences).
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO fit_parser', target_schema);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA %I TO fit_parser', target_schema);
    EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO fit_parser', target_schema);
    EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT, INSERT, UPDATE ON TABLES TO fit_parser', target_schema);
    EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT USAGE, SELECT ON SEQUENCES TO fit_parser', target_schema);
END
$$;

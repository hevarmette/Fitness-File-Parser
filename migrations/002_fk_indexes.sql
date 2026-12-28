-- Migration 002: Foreign-key indexes on the active search_path schema.
-- Run once per schema (primary schema and each comparison/student schema)
-- with search_path set to <schema>, public:
--
--   PGOPTIONS="-c search_path=<schema>,public" \
--     psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/002_fk_indexes.sql

CREATE INDEX IF NOT EXISTS idx_record_activity_ts ON record (activity_id, "timestamp");
CREATE INDEX IF NOT EXISTS idx_lap_activity ON lap (activity_id);
CREATE INDEX IF NOT EXISTS idx_session_activity ON session (activity_id);
CREATE INDEX IF NOT EXISTS idx_event_activity ON event (activity_id);
CREATE INDEX IF NOT EXISTS idx_length_activity ON length (activity_id);
CREATE INDEX IF NOT EXISTS idx_file_id_activity ON file_id (activity_id);

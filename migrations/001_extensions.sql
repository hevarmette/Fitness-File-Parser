-- Migration 001: Required PostgreSQL extensions.
-- Safe to run repeatedly; installs pg_trgm in public for fuzzy search and
-- similar-activity queries.

CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

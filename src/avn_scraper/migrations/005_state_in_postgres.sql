-- What the scraper used to keep only in files under data/ moves here (raw pages stay on disk).

-- Memory between runs, one row per kind (was data/cache/<name>.json):
--   endpoints     feeds and sitemaps found per outlet
--   listing_seen  article ids seen on section pages, so paging stops where the last run reached
--   wp_api        outlets whose WordPress post list refused us
--   host_blocks   sites on a block cooldown, and until when
CREATE TABLE scraper_state (
    name TEXT PRIMARY KEY,
    data JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The first block pages per host (were data/logs/blocks/<date>/<run>/blocked/*.html, which
-- were never imported). Block-log files are now only staging: deleted once imported.
ALTER TABLE block_log_events ADD COLUMN sample_html TEXT;
COMMENT ON COLUMN block_log_runs.file_name IS 'staging file it was imported from, under data/logs/blocks/ (deleted after import)';

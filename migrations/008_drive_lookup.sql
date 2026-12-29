-- 008_drive_lookup: bounded retries of a document Drive could not find (docs/Architecture.md §5).
-- Additive and forward-only: one new table, no ALTER and no backfill. A page already recorded as
-- `drive_not_found` has no row here, so its document is due at once.

-- One row per document whose latest Drive answer was `drive_not_found`. Any other answer (text,
-- or another quality note) deletes it; an environment failure leaves it alone.
CREATE TABLE drive_lookup (
  document_id  INTEGER PRIMARY KEY REFERENCES document(document_id),
  misses       INTEGER NOT NULL,
  last_miss_at TEXT NOT NULL
);

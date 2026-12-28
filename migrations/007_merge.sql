-- 007_merge: joining two partial scans into one document (docs/Architecture.md §6).
-- Additive and forward-only: two new tables and two views, no ALTER and no rewrite, so
-- re-running `migrate` is a no-op via schema_migrations.

-- One row per applied merge, written before any file moves. completed_at NULL = interrupted:
-- `undo <plan_id>` finishes the recovery.
CREATE TABLE merge_log (
  merge_id      INTEGER PRIMARY KEY,
  plan_id       TEXT UNIQUE NOT NULL,
  merged_sha256 TEXT NOT NULL,
  merged_path   TEXT NOT NULL,          -- relative to [paths].root, forward slashes
  page_count    INTEGER NOT NULL,
  page_runs     TEXT NOT NULL,          -- JSON [[part, first, last], ...], 1-based
  applied_at    TEXT NOT NULL,
  completed_at  TEXT,
  undone_at     TEXT
);

-- The two parts of each merge. Retiring a part is an ordinary move, so it is a move_log row.
CREATE TABLE merge_part (
  merge_id    INTEGER NOT NULL REFERENCES merge_log(merge_id),
  position    INTEGER NOT NULL,         -- 1 or 2
  document_id INTEGER NOT NULL REFERENCES document(document_id),
  page_count  INTEGER NOT NULL,
  move_id     INTEGER NOT NULL REFERENCES move_log(move_id),
  PRIMARY KEY (merge_id, position)
);

-- The only definition of "superseded": a part of a merge that completed and stands.
CREATE VIEW superseded AS
  SELECT p.document_id AS document_id, m.merged_sha256 AS superseded_by
    FROM merge_part p
    JOIN merge_log m ON m.merge_id = p.merge_id
   WHERE m.completed_at IS NOT NULL AND m.undone_at IS NULL;

-- The only definition of what `find` and dedup hide: superseded parts, and the merged document
-- of an undone merge once no live file holds it. The JOIN is inner on purpose: an interrupted
-- merge may never have had a document row, and one NULL here would empty every NOT IN.
CREATE VIEW merge_hidden AS
  SELECT document_id FROM superseded
  UNION
  SELECT d.document_id
    FROM merge_log m
    JOIN document d ON d.sha256 = m.merged_sha256
   WHERE m.undone_at IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM occurrence o
                      WHERE o.document_id = d.document_id AND o.missing_since IS NULL);

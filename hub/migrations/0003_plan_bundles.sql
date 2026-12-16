-- Plan bundles (spec plan-bundles, Interfaces: Schema and migration). Additive only.
-- File rows live in task_docs (kind = 'plan', name = relative path). This table holds the header.
CREATE TABLE plan_bundles (
  task_id TEXT PRIMARY KEY,
  rev INTEGER NOT NULL,
  layout TEXT NOT NULL CHECK (layout IN ('tier2','tier3')),
  spec_path TEXT,
  manifest TEXT NOT NULL,
  total_bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  pushed_at TEXT NOT NULL,
  pushed_by TEXT NOT NULL
);

ALTER TABLE projects ADD COLUMN plan_dir TEXT;
ALTER TABLE devices ADD COLUMN model_pairs TEXT;

-- Migration 0002: runs, checkpoints, run_events. Additive.
-- Run times are integer epoch ms. "commit" is quoted.
-- log_tail and base_sha are additive nullable columns.

CREATE TABLE runs (
  id TEXT PRIMARY KEY,
  task_id TEXT,
  op_id TEXT,
  state TEXT NOT NULL,
  result TEXT,
  runner TEXT,
  agent TEXT,
  model TEXT,
  project TEXT,
  attempt INTEGER NOT NULL DEFAULT 0,
  lost INTEGER NOT NULL DEFAULT 0,
  epoch INTEGER NOT NULL DEFAULT 0,
  worker TEXT,
  run_token_hash TEXT,
  lease_until INTEGER,
  beat_at INTEGER,
  progress_at INTEGER,
  attempt_started INTEGER,
  started_at INTEGER,
  ended_at INTEGER,
  run_at INTEGER,
  snapshot TEXT,
  started INTEGER NOT NULL DEFAULT 0,
  queued_at INTEGER,
  mode TEXT,
  timeout_min INTEGER,
  stale_min INTEGER,
  day_cap INTEGER,
  refused_by TEXT NOT NULL DEFAULT '[]',
  branch TEXT,
  pr_url TEXT,
  fix_rounds INTEGER NOT NULL DEFAULT 0,
  answer TEXT,
  reason TEXT,
  log_tail TEXT,
  base_sha TEXT
);
CREATE UNIQUE INDEX idx_runs_op_id ON runs(op_id);
CREATE INDEX idx_runs_state_run_at ON runs(state, run_at);

CREATE TABLE checkpoints (
  run_id TEXT NOT NULL,
  n INTEGER NOT NULL,
  title TEXT,
  state TEXT,
  "commit" TEXT,
  epoch INTEGER NOT NULL DEFAULT 0,
  at INTEGER,
  PRIMARY KEY (run_id, n)
);

CREATE TABLE run_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  epoch INTEGER NOT NULL DEFAULT 0,
  kind TEXT NOT NULL,
  text TEXT,
  at INTEGER
);
CREATE INDEX idx_run_events_run_id ON run_events(run_id);

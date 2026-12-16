-- Migration 0001: core tables and seeds.
-- Run tables come in 0002. "column", "order", "trigger", "key", "next" are quoted.
-- Task times: ISO text. Receipt, device, error times: integer epoch ms.

CREATE TABLE tasks (
  id TEXT PRIMARY KEY,
  code INTEGER,
  name TEXT,
  status TEXT,
  section TEXT,
  priority TEXT,
  size TEXT,
  profile TEXT,
  due TEXT,
  remind TEXT,
  on_deck INTEGER NOT NULL DEFAULT 0,
  done_when TEXT,
  next_action TEXT,
  last_worked TEXT,
  completed_on TEXT,
  created TEXT,
  updated TEXT,
  notion_id TEXT,
  project TEXT,
  inbox INTEGER NOT NULL DEFAULT 0,
  private INTEGER NOT NULL DEFAULT 0,
  delegate INTEGER,
  runner TEXT,
  agent TEXT,
  model TEXT,
  "column" TEXT,
  run_at TEXT,
  blocked_by TEXT DEFAULT NULL,
  checks TEXT DEFAULT NULL,
  body TEXT NOT NULL DEFAULT '',
  body_rev INTEGER NOT NULL DEFAULT 0,
  rev INTEGER NOT NULL DEFAULT 0,
  deleted_at TEXT
);
CREATE UNIQUE INDEX idx_tasks_code ON tasks(code);
CREATE INDEX idx_tasks_status_section ON tasks(status, section);
CREATE INDEX idx_tasks_column ON tasks("column");
CREATE INDEX idx_tasks_updated ON tasks(updated);

CREATE TABLE code_counter (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  "next" INTEGER NOT NULL
);

CREATE TABLE task_docs (
  task_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  rev INTEGER NOT NULL DEFAULT 1,
  text TEXT NOT NULL DEFAULT '',
  size INTEGER NOT NULL DEFAULT 0,
  updated TEXT,
  updated_by TEXT,
  agent_draft INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (task_id, kind, name)
);

CREATE TABLE sections (
  id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  icon TEXT NOT NULL,
  color TEXT NOT NULL,
  "order" INTEGER NOT NULL,
  description TEXT,
  archived INTEGER NOT NULL DEFAULT 0,
  rev INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE projects (
  id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  repo TEXT,
  default_runner TEXT,
  runner_config TEXT,
  checks TEXT,
  limits TEXT,
  auto_accept INTEGER NOT NULL DEFAULT 0,
  icon TEXT,
  color TEXT,
  "order" INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0,
  rev INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE columns (
  id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  stage TEXT NOT NULL,
  "order" INTEGER NOT NULL,
  "trigger" TEXT NOT NULL,
  system_prompt TEXT,
  on_success TEXT,
  on_failure TEXT,
  gate TEXT,
  archived INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE changes (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  entity TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  field TEXT,
  old TEXT,
  new TEXT,
  actor TEXT,
  op_id TEXT,
  client_at TEXT,
  at TEXT NOT NULL
);
CREATE INDEX idx_changes_op_id ON changes(op_id);

CREATE TABLE outbox_receipts (
  op_id TEXT PRIMARY KEY,
  device TEXT NOT NULL,
  nonce TEXT NOT NULL,
  status TEXT NOT NULL,
  result TEXT,
  at INTEGER NOT NULL
);

CREATE TABLE devices (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  scope TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  prev_token_hash TEXT,
  prev_valid_until INTEGER,
  created INTEGER NOT NULL,
  last_seen INTEGER,
  client_version TEXT,
  revoked_at INTEGER
);

CREATE TABLE errors (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  kind TEXT NOT NULL,
  message TEXT,
  context TEXT,
  at INTEGER NOT NULL
);

CREATE TABLE counters (
  day TEXT NOT NULL,
  "key" TEXT NOT NULL,
  n INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, "key")
);

CREATE TABLE meta (
  "key" TEXT PRIMARY KEY,
  value TEXT
);

-- Seeds
INSERT INTO code_counter (id, "next") VALUES (1, 1);
INSERT INTO meta ("key", value) VALUES ('schema_version', '1'), ('mode', 'shadow');

-- Sections: labels from the legacy file store labels (emoji stripped), icons from app.js KNOWN (inner SVG as-is).
-- app.css has no per-section color; the app shows a section in var(--primary) #6750A4.
-- to-learn has no KNOWN icon: book icon.
INSERT INTO sections (id, label, icon, color, "order", description, archived, rev) VALUES
  ('working', 'Working', '<path d="M13 3 5 13h6l-1 8 8-10h-6z"/>', '#6750A4', 1, NULL, 0, 0),
  ('pending', 'Pending', '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>', '#6750A4', 2, NULL, 0, 0),
  ('todo', 'To-Do', '<circle cx="12" cy="12" r="9"/><path d="m8 12.5 3 3 5-6"/>', '#6750A4', 3, NULL, 0, 0),
  ('idea', 'Idea', '<path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z"/>', '#6750A4', 4, NULL, 0, 0),
  ('enhancement', 'Enhancement', '<path d="M12 3c.6 4.5 2.5 6.4 7 7-4.5.6-6.4 2.5-7 7-.6-4.5-2.5-6.4-7-7 4.5-.6 6.4-2.5 7-7z"/>', '#6750A4', 5, NULL, 0, 0),
  ('backlog', 'Backlog', '<path d="M4 7h16M5 7v12h14V7M9 12h6"/><path d="M4 4h16v3H4z"/>', '#6750A4', 6, NULL, 0, 0),
  ('to-learn', 'To Learn', '<path d="M4 19.5V5a2 2 0 0 1 2-2h14v14H6a2 2 0 0 0-2 2zm0 0A2 2 0 0 0 6 21h14"/>', '#6750A4', 7, NULL, 0, 0);

-- Columns. Only Run triggers automatically.
INSERT INTO columns (id, label, stage, "order", "trigger", system_prompt, on_success, on_failure, gate, archived) VALUES
  ('idea', 'Idea', 'idea', 1, 'manual', NULL, NULL, NULL, 'none', 0),
  ('spec', 'Spec', 'spec', 2, 'manual', NULL, NULL, NULL, 'none', 0),
  ('plan', 'Plan', 'plan', 3, 'manual', NULL, NULL, NULL, 'none', 0),
  ('ready', 'Ready', 'ready', 4, 'manual', NULL, NULL, NULL, 'ready_check', 0),
  ('run', 'Run', 'run', 5, 'auto', NULL, 'review', 'plan', 'caps_allowlist', 0),
  ('review', 'Review', 'review', 6, 'manual', NULL, 'done', 'plan', 'review', 0),
  ('done', 'Done', 'done', 7, 'manual', NULL, NULL, NULL, 'none', 0);

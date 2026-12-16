-- Migration 0006: run phase for mobile recovery (merge_close, merge_continue, split). Additive only.
ALTER TABLE runs ADD COLUMN phase TEXT NOT NULL DEFAULT 'run';

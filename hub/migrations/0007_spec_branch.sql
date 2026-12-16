-- Migration 0007: link tasks to a spec branch and path for mobile plan generation. Additive only.
ALTER TABLE tasks ADD COLUMN spec_branch TEXT;
ALTER TABLE tasks ADD COLUMN spec_path TEXT;

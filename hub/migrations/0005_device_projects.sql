-- Store each worker's reported projects list for run-start preflight checks.
ALTER TABLE devices ADD COLUMN projects TEXT;

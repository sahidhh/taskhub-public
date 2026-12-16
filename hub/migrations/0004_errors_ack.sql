-- Error ack. Additive only: a nullable ack time; NULL = not acked.
ALTER TABLE errors ADD COLUMN acked_at INTEGER;

-- queue block: a monotonic settle sequence (every settle/cancel/reap of a job takes the next number), so a
-- task-head snapshot can tell, without clocks, which jobs changed after it was read.
ALTER TABLE queue_jobs ADD COLUMN seq INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS queue_jobs_seq ON queue_jobs(seq);

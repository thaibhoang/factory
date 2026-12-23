-- Durable job queue (queue block). Timestamps: UTC ISO-8601 with microseconds and 'Z' (sortable as text).
CREATE TABLE IF NOT EXISTS queue_jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    project TEXT NOT NULL,
    subject TEXT NOT NULL,
    role TEXT,
    payload TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    not_before TEXT,
    priority INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT UNIQUE,
    lease_owner TEXT,
    lease_until TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS queue_jobs_ready ON queue_jobs(state, priority DESC, not_before, id);
CREATE INDEX IF NOT EXISTS queue_jobs_subject ON queue_jobs(project, subject);
CREATE TABLE IF NOT EXISTS queue_control (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS queue_merges (
    project TEXT NOT NULL,
    task TEXT NOT NULL,
    feature TEXT NOT NULL,
    sha TEXT NOT NULL,
    merged_at TEXT NOT NULL,
    PRIMARY KEY (project, task)
);

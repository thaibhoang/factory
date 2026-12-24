-- core: what humans ask of the factory (features) and what the factory asks of humans (human_requests)
CREATE TABLE features (
    project TEXT NOT NULL,
    id TEXT NOT NULL,
    request TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project, id)
);
CREATE TABLE human_requests (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    subject TEXT NOT NULL,
    role TEXT,
    cause TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}',
    run_id TEXT,
    job_id TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    answer TEXT,
    closed_by TEXT,
    closed_at TEXT,
    next_job_id TEXT
);
CREATE INDEX human_requests_subject ON human_requests(project, subject);
CREATE UNIQUE INDEX human_requests_open_job ON human_requests(job_id) WHERE state = 'open';
-- extra budget a human granted; level/key as in cost.budget.Level, day = '' for levels that are not per day
CREATE TABLE budget_grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    key TEXT NOT NULL,
    day TEXT NOT NULL DEFAULT '',
    usd REAL NOT NULL,
    request_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX budget_grants_key ON budget_grants(level, key, day);

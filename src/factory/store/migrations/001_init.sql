-- core: runs, events, native handoffs and findings (NullContext)
CREATE TABLE runs (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    role TEXT NOT NULL,
    subject TEXT NOT NULL,
    job_id TEXT,
    attempt INTEGER NOT NULL DEFAULT 1,
    model TEXT NOT NULL,
    effort TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    exit_code INTEGER,
    kill_reason TEXT,
    session_id TEXT,
    transcript_path TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    num_turns INTEGER NOT NULL DEFAULT 0,
    pack_hash TEXT,
    pack_tokens INTEGER,
    handoff_id TEXT,
    labels TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX runs_subject ON runs(project, subject);

CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    project TEXT NOT NULL,
    subject TEXT,
    role TEXT,
    run_id TEXT,
    job_id TEXT,
    data TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX events_kind ON events(kind);
CREATE INDEX events_subject ON events(project, subject);
CREATE INDEX events_run ON events(run_id);

CREATE TABLE handoffs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    id TEXT NOT NULL,
    subject TEXT NOT NULL,
    from_role TEXT NOT NULL,
    to_role TEXT NOT NULL,
    status TEXT NOT NULL,
    created TEXT NOT NULL,
    body TEXT NOT NULL,
    UNIQUE (project, id)
);
CREATE INDEX handoffs_subject ON handoffs(project, subject);

CREATE TABLE findings (
    project TEXT NOT NULL,
    id TEXT NOT NULL,
    subject TEXT NOT NULL,
    sev TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    at TEXT,
    msg TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    rounds INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'gate',
    claim TEXT,
    updated TEXT NOT NULL,
    PRIMARY KEY (project, id)
);
CREATE INDEX findings_subject ON findings(project, subject);

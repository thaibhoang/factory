-- evals + learning (group 4): golden-task eval runs/results, finding occurrences, learning proposals
CREATE TABLE eval_runs (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    git_sha TEXT NOT NULL,
    suite TEXT NOT NULL,
    fake TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX eval_runs_label ON eval_runs(label, started_at);
CREATE TABLE eval_results (
    run_id TEXT NOT NULL REFERENCES eval_runs(id),
    task_id TEXT NOT NULL,
    passed INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    cost_usd REAL NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    rounds INTEGER NOT NULL DEFAULT 0,
    wall_s REAL NOT NULL DEFAULT 0,
    escalations INTEGER NOT NULL DEFAULT 0,
    loop_kills INTEGER NOT NULL DEFAULT 0,
    verify_fails INTEGER NOT NULL DEFAULT 0,
    failures TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (run_id, task_id)
);
CREATE TABLE finding_occurrences (
    project TEXT NOT NULL,
    subject TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    signature TEXT NOT NULL,
    sig_key TEXT NOT NULL,
    sev TEXT NOT NULL,
    source TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT '',
    msg TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL,
    PRIMARY KEY (project, subject, finding_id)
);
CREATE INDEX finding_occurrences_sig ON finding_occurrences(signature, ts);
CREATE TABLE proposals (
    id TEXT PRIMARY KEY,
    signature TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    title TEXT NOT NULL,
    patch TEXT NOT NULL,
    path TEXT NOT NULL,
    occurrences INTEGER NOT NULL,
    subjects INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT
);

-- web: the one login account and its sessions (times are epoch seconds)
CREATE TABLE web_account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    password_hash TEXT NOT NULL,
    set_at REAL NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    blocked_until REAL
);
CREATE TABLE web_sessions (
    token_hash TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

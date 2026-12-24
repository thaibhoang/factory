-- core: a submit that carries a key creates its feature once, however often it arrives
CREATE TABLE submit_keys (
    key TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    feature_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);

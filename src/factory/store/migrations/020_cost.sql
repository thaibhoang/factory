-- cost: one row per finished run with the cost the budgets count (reported by the runner, or computed)
CREATE TABLE run_costs (
    run_id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    subject TEXT NOT NULL,
    feature TEXT,
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    day TEXT NOT NULL,
    ts TEXT NOT NULL,
    reported_usd REAL NOT NULL DEFAULT 0,
    computed_usd REAL,
    cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX run_costs_day ON run_costs(day, project);
CREATE INDEX run_costs_feature ON run_costs(project, feature);
CREATE INDEX run_costs_subject ON run_costs(project, subject);

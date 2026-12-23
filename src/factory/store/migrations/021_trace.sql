-- trace: transcript summary per run (tool calls by name, turns, tool bytes)
CREATE TABLE run_traces (
    run_id TEXT PRIMARY KEY,
    turns INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    tools TEXT NOT NULL DEFAULT '{}',
    tool_input_bytes INTEGER NOT NULL DEFAULT 0,
    tool_result_bytes INTEGER NOT NULL DEFAULT 0
);

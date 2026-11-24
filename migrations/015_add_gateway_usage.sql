-- Migration 015: Model gateway usage ledger
-- One row per language-model request: who, which route and data policy,
-- which task, tokens, cost and latency. Used for per-teacher monthly caps.

CREATE TABLE IF NOT EXISTS gateway_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    route TEXT NOT NULL,
    model TEXT NOT NULL,
    policy TEXT NOT NULL,
    task TEXT NOT NULL,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0,
    latency_ms INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_gateway_usage_user_month ON gateway_usage(user_id, created_at);

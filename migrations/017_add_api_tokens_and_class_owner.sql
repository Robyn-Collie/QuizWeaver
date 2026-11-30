-- Migration 017: Public API tokens and class-section ownership (ADR 0006)
--
-- api_tokens: personal access tokens for the REST API. Only a SHA-256 hash
-- of each token is stored; the token itself is shown once, when created.
-- Scope is 'read' or 'write' (write includes read).
--
-- classes.owner_id: the teacher a class section belongs to. NULL means the
-- class is shared (every class created before this migration), so existing
-- installs keep working. The ALTER TABLE comes last because the migration
-- runner stops a file at a "duplicate column" error on re-runs.

CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL DEFAULT 'read',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_used_at TIMESTAMP,
    revoked_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_api_tokens_user ON api_tokens(user_id);

-- No ON DELETE SET NULL: NULL means shared, so removing a teacher must never
-- turn their classes into shared ones. A dangling owner_id fails closed.
ALTER TABLE classes ADD COLUMN owner_id INTEGER REFERENCES users(id);

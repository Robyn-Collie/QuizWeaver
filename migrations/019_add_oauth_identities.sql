-- Migration 019: Optional OAuth sign-in identities (ADR 0008)
--
-- oauth_identities: links a Google or Microsoft account to a QuizWeaver
-- teacher. An identity is the pair (provider, subject): the identity
-- provider's stable, never-reassigned user id (the ID token's "sub" claim).
-- Sign-in looks identities up by that pair only, never by email, so a
-- changed or reused email address cannot move an identity to another
-- teacher. "email" is a copy kept for the settings page. A teacher links at
-- most one account per provider.
--
-- Migration 018 is reserved for a parallel feature branch.

CREATE TABLE IF NOT EXISTS oauth_identities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    email TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_login_at TIMESTAMP,
    UNIQUE (provider, subject),
    UNIQUE (user_id, provider)
);

CREATE INDEX IF NOT EXISTS idx_oauth_identities_user ON oauth_identities(user_id);

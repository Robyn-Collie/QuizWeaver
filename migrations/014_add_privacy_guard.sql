-- Migration 014: Privacy guard terms
-- Roster names per class section and the teacher's never-send list.
-- These stay in the local database; the privacy guard reads them to redact
-- every outbound language-model request (see src/privacy_guard.py).

CREATE TABLE IF NOT EXISTS roster_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    display_name TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_roster_entries_class ON roster_entries(class_id);

CREATE TABLE IF NOT EXISTS never_send_terms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    term TEXT NOT NULL UNIQUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

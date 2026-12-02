-- Migration 018: Model Lab comparisons (ADR 0010)
-- One saved side-by-side run of a context pack on two or three model routes:
-- per route its policy tag, status, generated questions, harness metrics,
-- cost and latency, plus deterministic notes. No prompt text is stored.
-- (Migration 017 is reserved for the service layer's API tokens.)

CREATE TABLE IF NOT EXISTS model_lab_comparisons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    context_pack_id INTEGER REFERENCES context_packs(id) ON DELETE SET NULL,
    pack_name TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_model_lab_comparisons_class ON model_lab_comparisons(class_id);

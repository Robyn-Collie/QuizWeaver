-- Migration 016: Context packs (ADR 0004)
-- Saved, teacher-reviewed classroom context for one class section: grade,
-- standards text, what was taught, whole-class needs and teacher notes.
-- Packs are validated before saving: no roster names, contact details,
-- ID numbers or per-student needs.

CREATE TABLE IF NOT EXISTS context_packs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_context_packs_class ON context_packs(class_id);

-- Glass Box info for lesson plans (which context pack pieces were used).
ALTER TABLE lesson_plans ADD COLUMN generation_metadata TEXT;

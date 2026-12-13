-- What a pending grant request asked for, so the console can show it next to the rule and reason.
-- `requested_scope` is `session`, `duration` or empty (read as `session`).
ALTER TABLE grants ADD COLUMN requested_scope TEXT NOT NULL DEFAULT '';
ALTER TABLE grants ADD COLUMN requested_duration_ms INTEGER;

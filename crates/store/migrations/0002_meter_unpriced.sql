-- A model with no price row is recorded with a NULL cost, never zero: `usd` becomes nullable.
-- SQLite cannot drop NOT NULL in place, so the table is rebuilt; ids are kept.
CREATE TABLE meter_new (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms         INTEGER NOT NULL,
    session       TEXT NOT NULL DEFAULT '',
    plugin        TEXT NOT NULL DEFAULT '',
    model         TEXT NOT NULL,
    purpose       TEXT NOT NULL DEFAULT '',
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    usd           REAL,
    list_price    INTEGER NOT NULL DEFAULT 0
);
INSERT INTO meter_new SELECT id, ts_ms, session, plugin, model, purpose, input_tokens, output_tokens, usd, list_price FROM meter;
DROP TABLE meter;
ALTER TABLE meter_new RENAME TO meter;
CREATE INDEX meter_ts ON meter(ts_ms);

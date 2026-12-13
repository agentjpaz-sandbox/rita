-- Core tables. Migrations are applied once, in file-name order, and never edited after merge:
-- add a new numbered file instead.

CREATE TABLE audit (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms      INTEGER NOT NULL,
    session    TEXT NOT NULL DEFAULT '',
    event      TEXT NOT NULL,
    tool       TEXT NOT NULL DEFAULT '',
    decision   TEXT NOT NULL,
    rule       TEXT NOT NULL DEFAULT '',
    layer      TEXT NOT NULL DEFAULT '',
    plugin     TEXT NOT NULL DEFAULT '',
    grant_name TEXT NOT NULL DEFAULT '',
    input_hash TEXT NOT NULL DEFAULT '',
    reason     TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    prev       TEXT NOT NULL,
    hash       TEXT NOT NULL
);
CREATE INDEX audit_session ON audit(session, seq);
CREATE INDEX audit_decision ON audit(decision, seq);

-- The audit record is append-only: the database itself refuses changes.
CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;

CREATE TABLE grants (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    session      TEXT,
    status       TEXT NOT NULL,
    rule         TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    requested_ms INTEGER NOT NULL,
    decided_ms   INTEGER,
    expires_ms   INTEGER,
    decided_by   TEXT NOT NULL DEFAULT '',
    receipt      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX grants_name ON grants(name, status);

CREATE TABLE meter (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms         INTEGER NOT NULL,
    session       TEXT NOT NULL DEFAULT '',
    plugin        TEXT NOT NULL DEFAULT '',
    model         TEXT NOT NULL,
    purpose       TEXT NOT NULL DEFAULT '',
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    usd           REAL NOT NULL DEFAULT 0,
    list_price    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX meter_ts ON meter(ts_ms);

CREATE TABLE plugin_usage (
    plugin        TEXT NOT NULL,
    day           TEXT NOT NULL,
    calls         INTEGER NOT NULL DEFAULT 0,
    wall_us_total INTEGER NOT NULL DEFAULT 0,
    wall_us_max   INTEGER NOT NULL DEFAULT 0,
    timeouts      INTEGER NOT NULL DEFAULT 0,
    errors        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (plugin, day)
);

-- Namespaced key/value documents: plugin state (`plugin:<name>`) and small core records.
CREATE TABLE kv (
    ns         TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    updated_ms INTEGER NOT NULL,
    PRIMARY KEY (ns, key)
);

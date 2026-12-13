"""Where meter rows live. A store implements six methods; nothing else in the plugin touches
storage, so the integrator can put the ledger in the core's own database.

    add(row) -> (id, inserted)      a repeated call_id is not inserted twice
    rows(since, until, limit, newest_first) -> [row]     ts in [since, until)
    spend(since, until) -> {"usd", "calls", "unpriced"}  unpriced = rows whose usd is null
    update(id, changes)             used only to price a row whose cost was null
    get_meta(key) -> str | None
    set_meta(key, value)

Every method may raise; callers treat that as "the ledger cannot be read", never as zero spend.
"""
import json
import sqlite3

# The single meter row. Order is the column order.
COLUMNS = (
    "ts", "session_id", "run_id", "trace_id", "call_id", "plugin", "purpose",
    "provider", "model_key", "model_id", "billing",
    "tokens_in_uncached", "tokens_cache_read", "tokens_cache_write", "tokens_out", "tokens_reasoning",
    "usd", "equivalent_usd", "estimate", "price_source", "price_table_version",
    "duration_ms", "outcome", "flags", "ingested_at",
)
_TYPES = {
    "ts": "REAL NOT NULL", "ingested_at": "REAL NOT NULL", "usd": "REAL", "equivalent_usd": "REAL",
    "estimate": "INTEGER NOT NULL", "duration_ms": "REAL", "flags": "TEXT NOT NULL",
    "tokens_in_uncached": "INTEGER", "tokens_cache_read": "INTEGER", "tokens_cache_write": "INTEGER",
    "tokens_out": "INTEGER", "tokens_reasoning": "INTEGER",
}


def _window(row, since, until):
    return (since is None or row["ts"] >= since) and (until is None or row["ts"] < until)


class MemoryStore:
    """The fake, and the reference behaviour."""

    def __init__(self):
        self._rows = []
        self._meta = {}

    def add(self, row):
        call_id = row.get("call_id")
        if call_id is not None:
            for existing in self._rows:
                if existing["call_id"] == call_id:
                    return existing["id"], False
        stored = {"id": len(self._rows) + 1, **{c: row.get(c) for c in COLUMNS}}
        self._rows.append(stored)
        return stored["id"], True

    def rows(self, since=None, until=None, limit=None, newest_first=False):
        out = [dict(r) for r in self._rows if _window(r, since, until)]
        out.sort(key=lambda r: (r["ts"], r["id"]), reverse=newest_first)
        return out[:limit] if limit else out

    def spend(self, since=None, until=None):
        rows = [r for r in self._rows if _window(r, since, until)]
        return {
            "usd": sum(r["usd"] for r in rows if r["usd"] is not None),
            "calls": len(rows),
            "unpriced": sum(1 for r in rows if r["usd"] is None),
        }

    def update(self, row_id, changes):
        for r in self._rows:
            if r["id"] == row_id:
                r.update({c: v for c, v in changes.items() if c in COLUMNS})

    def get_meta(self, key):
        return self._meta.get(key)

    def set_meta(self, key, value):
        self._meta[key] = str(value)


class SqliteStore:
    """SQLite (standard library). Pass a path, or an open connection to share a database: the
    tables are `<table>` and `<table>_meta`, created if absent."""

    def __init__(self, database, table="meter_ledger"):
        if not table.replace("_", "").isalnum():
            raise ValueError("table name must be letters, digits and underscores")
        self.table = table
        self._own = not isinstance(database, sqlite3.Connection)
        self.conn = sqlite3.connect(database, timeout=10) if self._own else database
        cols = ", ".join(f"{c} {_TYPES.get(c, 'TEXT')}" for c in COLUMNS)
        with self.conn:
            self.conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY AUTOINCREMENT, {cols})")
            self.conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_call ON {table}(call_id) WHERE call_id IS NOT NULL")
            self.conn.execute(f"CREATE INDEX IF NOT EXISTS {table}_ts ON {table}(ts)")
            self.conn.execute(f"CREATE TABLE IF NOT EXISTS {table}_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def add(self, row):
        values = [row.get(c) for c in COLUMNS]
        values[COLUMNS.index("flags")] = json.dumps(list(row.get("flags") or []))
        values[COLUMNS.index("estimate")] = 1 if row.get("estimate") else 0
        marks = ", ".join("?" for _ in COLUMNS)
        try:
            with self.conn:
                cur = self.conn.execute(f"INSERT INTO {self.table} ({', '.join(COLUMNS)}) VALUES ({marks})", values)
            return cur.lastrowid, True
        except sqlite3.IntegrityError:
            found = self.conn.execute(f"SELECT id FROM {self.table} WHERE call_id = ?", (row.get("call_id"),)).fetchone()
            if found is None:
                raise
            return found[0], False

    def _where(self, since, until):
        clauses, args = [], []
        if since is not None:
            clauses.append("ts >= ?")
            args.append(since)
        if until is not None:
            clauses.append("ts < ?")
            args.append(until)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), args

    def rows(self, since=None, until=None, limit=None, newest_first=False):
        where, args = self._where(since, until)
        order = "DESC" if newest_first else "ASC"
        sql = f"SELECT id, {', '.join(COLUMNS)} FROM {self.table}{where} ORDER BY ts {order}, id {order}"
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        out = []
        for values in self.conn.execute(sql, args):
            row = dict(zip(("id",) + COLUMNS, values))
            row["flags"] = json.loads(row["flags"])
            row["estimate"] = bool(row["estimate"])
            out.append(row)
        return out

    def spend(self, since=None, until=None):
        where, args = self._where(since, until)
        usd, calls, unpriced = self.conn.execute(
            f"SELECT COALESCE(SUM(usd), 0.0), COUNT(*), COALESCE(SUM(usd IS NULL), 0) FROM {self.table}{where}", args
        ).fetchone()
        return {"usd": float(usd), "calls": int(calls), "unpriced": int(unpriced)}

    def update(self, row_id, changes):
        changes = {c: v for c, v in changes.items() if c in COLUMNS}
        if "flags" in changes:
            changes["flags"] = json.dumps(list(changes["flags"] or []))
        if "estimate" in changes:
            changes["estimate"] = 1 if changes["estimate"] else 0
        if changes:
            sets = ", ".join(f"{c} = ?" for c in changes)
            with self.conn:
                self.conn.execute(f"UPDATE {self.table} SET {sets} WHERE id = ?", [*changes.values(), row_id])

    def get_meta(self, key):
        found = self.conn.execute(f"SELECT value FROM {self.table}_meta WHERE key = ?", (key,)).fetchone()
        return found[0] if found else None

    def set_meta(self, key, value):
        with self.conn:
            self.conn.execute(
                f"INSERT INTO {self.table}_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def close(self):
        self.conn.close()

    def __del__(self):
        if getattr(self, "_own", False):
            self.conn.close()

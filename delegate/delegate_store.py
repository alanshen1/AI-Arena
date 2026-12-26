"""SQLite storage for Delegate (spec §8).

Owns ``delegate.db`` only. The three DDL segments in ``schema/`` are copied
byte-for-byte from the spec; do not edit them here.
"""
import sqlite3
import sys
from pathlib import Path

SCHEMA_DIR = Path(__file__).resolve().parent / "schema"
SEGMENTS = (
    (1, "readonly", "001_readonly.sql"),
    (2, "collaboration", "002_collaboration.sql"),
    (3, "application", "003_application.sql"),
)
MAX_SUPPORTED = SEGMENTS[-1][0]


class StoreError(Exception):
    code = "STORE_ERROR"


class UnrecognizedDatabase(StoreError):
    """Non-empty database that is not a Delegate database. Never written."""

    code = "UNRECOGNIZED_DATABASE"


class SchemaTooNew(StoreError):
    code = "SCHEMA_TOO_NEW"


class SchemaInconsistent(StoreError):
    code = "SCHEMA_INCONSISTENT"


class WeakStorage(StoreError):
    """Durability settings could not be confirmed. Diagnostics only."""

    code = "WEAK_STORAGE"


def connect(db_path, *, verify=True):
    """Open one write connection, apply the per-connection settings and
    read them back. Every connection must do this for itself (spec §8)."""
    conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    in_memory = str(db_path) == ":memory:"
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if not in_memory:
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    if sys.platform == "darwin":
        conn.execute("PRAGMA fullfsync = ON")
    if verify:
        settings = read_settings(conn)
        problems = []
        if settings["foreign_keys"] != 1:
            problems.append("foreign_keys")
        if settings["synchronous"] < 2:
            problems.append("synchronous")
        if not in_memory and settings["journal_mode"] != "wal":
            # A rollback journal is acceptable only with synchronous=EXTRA.
            if settings["synchronous"] < 3:
                problems.append("journal_mode")
        if sys.platform == "darwin" and settings["fullfsync"] != 1:
            problems.append("fullfsync")
        if problems:
            conn.close()
            raise WeakStorage("cannot confirm durable settings: " + ", ".join(problems))
    return conn


def read_settings(conn):
    one = lambda sql: conn.execute(sql).fetchone()[0]
    return {
        "foreign_keys": one("PRAGMA foreign_keys"),
        "synchronous": one("PRAGMA synchronous"),
        "journal_mode": str(one("PRAGMA journal_mode")).lower(),
        "fullfsync": one("PRAGMA fullfsync"),
        "busy_timeout": one("PRAGMA busy_timeout"),
    }


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def installed_versions(conn):
    if "delegate_schema_versions" not in _tables(conn):
        return []
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT version, label FROM delegate_schema_versions ORDER BY version")]


def inspect(conn):
    """Classify the database without writing to it."""
    tables = _tables(conn)
    if not tables:
        return {"state": "empty", "versions": []}
    if "delegate_schema_versions" not in tables or "delegations" not in tables:
        raise UnrecognizedDatabase("database is not empty and is not a Delegate database")
    versions = installed_versions(conn)
    numbers = [v for v, _ in versions]
    if numbers and max(numbers) > MAX_SUPPORTED:
        raise SchemaTooNew("database schema %d is newer than supported %d"
                           % (max(numbers), MAX_SUPPORTED))
    expected = [(v, label) for v, label, _ in SEGMENTS[:len(numbers)]]
    if versions != expected:
        raise SchemaInconsistent("schema versions %r do not match %r" % (versions, expected))
    return {"state": "delegate", "versions": versions}


def migrate(conn, target=1):
    """Install missing segments up to ``target``. P1 installs segment 1 only.

    Each segment runs in its own transaction and rolls back as a whole.
    The caller must hold the instance lock.
    """
    if not 1 <= target <= MAX_SUPPORTED:
        raise ValueError("unsupported target segment %r" % target)
    info = inspect(conn)
    done = {v for v, _ in info["versions"]}
    applied = []
    for version, label, filename in SEGMENTS:
        if version > target:
            break
        if version in done:
            continue
        script = (SCHEMA_DIR / filename).read_text(encoding="utf-8")
        try:
            conn.executescript(script)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        applied.append(version)
    conn.execute("PRAGMA foreign_keys = ON")
    after = inspect(conn)
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise SchemaInconsistent("foreign key violations after migration")
    return {"applied": applied, "versions": after["versions"]}


class Store:
    """Thin facade used by the server. One connection, one transaction at a time."""

    def __init__(self, conn):
        self.conn = conn

    @classmethod
    def open(cls, db_path, *, target=1):
        conn = connect(db_path)
        try:
            migrate(conn, target)
        except Exception:
            conn.close()
            raise
        return cls(conn)

    def close(self):
        self.conn.close()

    def settings(self):
        return read_settings(self.conn)

    def versions(self):
        return installed_versions(self.conn)

    def list_delegations(self, *, limit=50, before=None, status=None, pattern=None, active=False):
        """Newest first. ``before`` is the ``(created_at, id)`` of the last row already
        shown, so a page boundary never drops or repeats rows created in the same
        instant. ``active`` leaves finished delegations out."""
        sql = ("SELECT id, created_at, updated_at, goal, status, phase, outcome, pattern, "
               "plan_version, revision, call_limit, used, reserved, scope_json FROM delegations")
        where, args = [], []
        if before is not None:
            where.append("(created_at < ? OR (created_at = ? AND id < ?))")
            args += [before[0], before[0], before[1]]
        if active:
            where.append("status NOT IN ('done','failed','canceled')")
        if status:
            where.append("status = ?"); args.append(status)
        if pattern:
            where.append("pattern = ?"); args.append(pattern)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 201)))
        return [dict(r) for r in self.conn.execute(sql, args)]

    def active_counts(self):
        """Used by the idle/exit decision (spec §5.1 service liveness)."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM delegations WHERE status NOT IN ('done','failed','canceled')"
        ).fetchone()
        calls = self.conn.execute(
            "SELECT COUNT(*) FROM delegate_invocations "
            "WHERE state IN ('starting','running','collecting','unknown')").fetchone()
        return {"open_delegations": row[0], "active_invocations": calls[0]}

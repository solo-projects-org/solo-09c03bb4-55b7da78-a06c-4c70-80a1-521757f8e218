"""SQLite persistence for the switching service.

A single SQLite file holds the registered catalog (loops / fields / metrics),
the switch-request audit trail, and immutable per-version supply-list
snapshots (the "same version" contract consumed downstream).
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "energy.db"

_db_path: Path = Path(os.environ.get("ENERGY_DB", str(DEFAULT_DB_PATH)))


def set_db_path(path: str | os.PathLike[str]) -> None:
    """Point the service at a different SQLite file (tests / scripts)."""
    global _db_path
    _db_path = Path(path)


def get_db_path() -> Path:
    return _db_path


def connect() -> sqlite3.Connection:
    _db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS loops (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS fields (
    code                 TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    arrival_seconds      INTEGER NOT NULL CHECK (arrival_seconds BETWEEN 0 AND 86399),
    status               TEXT NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active','stopped')),
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    stopped_at           TEXT,
    stopped_request_id  INTEGER
);

CREATE TABLE IF NOT EXISTS field_loops (
    field_code  TEXT NOT NULL REFERENCES fields(code) ON DELETE CASCADE,
    loop_code   TEXT NOT NULL REFERENCES loops(code),
    position    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (field_code, loop_code)
);

CREATE TABLE IF NOT EXISTS metrics (
    code              TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    deadline_seconds  INTEGER NOT NULL CHECK (deadline_seconds BETWEEN 0 AND 86399),
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS metric_loops (
    metric_code  TEXT NOT NULL REFERENCES metrics(code) ON DELETE CASCADE,
    loop_code    TEXT NOT NULL REFERENCES loops(code),
    position     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (metric_code, loop_code)
);

-- One row per submitted switch group (both applied and blocked verdicts).
CREATE TABLE IF NOT EXISTS switch_requests (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    submitted_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    field_codes_json        TEXT NOT NULL,
    note                    TEXT,
    status                  TEXT NOT NULL CHECK (status IN ('applied','blocked')),
    catalog_version_before  INTEGER,
    catalog_version_after   INTEGER,
    result_json             TEXT NOT NULL
);

-- Immutable supply-list + formula snapshots; version 1 is the initial catalog.
CREATE TABLE IF NOT EXISTS supply_versions (
    version              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    switch_request_id    INTEGER REFERENCES switch_requests(id),
    note                 TEXT NOT NULL DEFAULT '',
    selection_policy     TEXT NOT NULL,
    snapshot_json        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_field_loops_loop ON field_loops(loop_code);
CREATE INDEX IF NOT EXISTS idx_metric_loops_loop ON metric_loops(loop_code);
CREATE INDEX IF NOT EXISTS idx_switch_requests_submitted ON switch_requests(submitted_at);
"""


def init_db(conn: sqlite3.Connection | None = None) -> sqlite3.Connection:
    """Create the schema if needed.

    If ``conn`` is omitted a new connection is opened and *returned open*;
    the caller owns it and must close it.
    """
    conn = conn or connect()
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def reset_database_file() -> None:
    """Delete the configured SQLite file (demo reset / test helpers)."""
    path = get_db_path()
    if path.exists():
        path.unlink()
    # Also drop any SQLite sidecar files.
    for suffix in ("-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists():
            sidecar.unlink()
    conn = init_db()
    conn.close()

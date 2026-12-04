"""Pytest fixtures: each test gets an isolated SQLite database + TestClient."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.seed import seed_demo


@pytest.fixture()
def api_client(tmp_path, monkeypatch) -> Iterator[TestClient]:
    db_path = tmp_path / "test-energy.db"
    db.set_db_path(db_path)
    monkeypatch.setenv("ENABLE_DEMO_ADMIN", "1")
    # Seed explicitly; lifespan auto-seed is a no-op once fields exist.
    conn = db.init_db()
    seed_demo(conn)
    conn.close()
    with TestClient(app) as client:
        yield client
    # Reset the global path so later test modules do not reuse a temp file.
    db.set_db_path(tmp_path.parent / "default-restore.db")


@pytest.fixture()
def fresh_client(tmp_path, monkeypatch) -> Iterator[TestClient]:
    """A client against an empty database with auto-seed disabled."""
    db.set_db_path(tmp_path / "fresh.db")
    monkeypatch.setenv("AUTO_SEED", "0")
    monkeypatch.setenv("ENABLE_DEMO_ADMIN", "1")
    db.init_db().close()
    with TestClient(app) as client:
        yield client
    db.set_db_path(tmp_path.parent / "default-restore.db")

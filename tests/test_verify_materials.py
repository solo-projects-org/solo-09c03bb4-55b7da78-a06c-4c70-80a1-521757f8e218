"""Tests for persisted per-version/per-metric recompute materials.

Covers the finance historical single-item flow:

* version+metric verify is served from narrow material rows only (no
  snapshot_json / live catalog reads);
* single-metric exact values and itemized contributions are identical to
  the same-version full snapshot recompute for every metric/version;
* absent metric/version answer 404 from the frozen index/probe;
* field circuit lists are normalized to one row per (version, field) and do
  not grow with metric reference count;
* missing/incomplete material falls back to the snapshot and is lazily
  repaired; write failures do not break verification and retry succeeds;
* materials survive a new connection / a fresh TestClient (restart);
* metrics without a formula keep the original ``no_formula`` rule.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db, materials, service
from app.main import app
from app.seed import seed_demo

GOOD_BATCH = ["F07", "F08", "F09", "F11", "F12"]

DAY_VALUES = {
    "C01": 10,
    "C02": 7,
    "C03": 0,
    "C04": 20,
    "C05": 11,
    "C06": 0,
    "C07": 30,
    "C08": 13,
    "C09": -4,
    "C10": 6,
}


@pytest.fixture()
def material_conn(tmp_path, monkeypatch):
    """A seeded demo SQLite DB with materials, on a raw service connection."""
    db.set_db_path(tmp_path / "materials.db")
    monkeypatch.setenv("ENABLE_DEMO_ADMIN", "1")
    conn = db.init_db()
    seed_demo(conn)  # publishes v1 and warms its materials
    try:
        yield conn
    finally:
        conn.close()
    db.set_db_path(tmp_path.parent / "default-restore.db")


def _all_checks(client, version: int, values: dict) -> dict[str, dict]:
    r = client.post("/api/v1/verify/formula", json={"version": version, "loop_values": values})
    assert r.status_code == 200, r.text
    return {c["metric_code"]: c for c in r.json()["checks"]}


# ---------------------------------------------------------------------------
# Storage shape / dedup
# ---------------------------------------------------------------------------

def test_material_tables_exist_with_normalized_primary_keys(material_conn):
    ddl = {
        row["name"]: row["sql"]
        for row in material_conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' "
            "AND name IN ('verify_version_index','verify_metric_material','verify_field_loop')"
        )
    }
    assert set(ddl) == {"verify_version_index", "verify_metric_material", "verify_field_loop"}
    assert "PRIMARY KEY (version, metric_code)" in ddl["verify_metric_material"]
    assert "PRIMARY KEY (version, field_code)" in ddl["verify_field_loop"]


def test_field_loop_lists_stored_once_per_version_field_not_per_reference(material_conn):
    conn = material_conn
    snapshot = service.get_version_snapshot(conn, 1)

    term_refs = 0
    distinct_fields: set[str] = set()
    for metric in snapshot["metrics"]:
        formula = metric.get("formula")
        if not formula:
            continue
        codes = [t["field_code"] for t in formula["terms"]]
        term_refs += len(codes)
        distinct_fields.update(codes)
    # Demo v1: 13 metric->field term references but only 7 distinct fields.
    assert term_refs == 13
    assert distinct_fields == {"F01", "F02", "F03", "F04", "F05", "F06", "F10"}

    summary = materials.materialize_version(conn, 1)  # idempotent re-prep
    assert summary["field_loop_rows"] == len(distinct_fields) == 7
    assert summary["term_field_references_written"] == 13

    rows = conn.execute(
        "SELECT field_code, loop_codes_json, COUNT(*) AS n FROM verify_field_loop "
        "WHERE version=1 GROUP BY field_code"
    ).fetchall()
    assert len(rows) == 7 and all(r["n"] == 1 for r in rows)
    f01 = next(r for r in rows if r["field_code"] == "F01")
    assert json.loads(f01["loop_codes_json"]) == ["C01", "C02"]
    # F01 is referenced by M-BAL, M-PEAK and M-WS1 yet has exactly one list.
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM verify_field_loop WHERE version=1 AND field_code='F01'"
    ).fetchone()["n"] == 1

    # Incremental single-metric preparation shares/upserts the same rows.
    conn.execute("DELETE FROM verify_field_loop WHERE version=1")
    conn.execute("DELETE FROM verify_metric_material WHERE version=1")
    conn.commit()
    materials.prepare_metric(conn, 1, "M-BAL")
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM verify_field_loop WHERE version=1"
    ).fetchone()["n"] == 4  # F01,F03,F05,F10
    materials.prepare_metric(conn, 1, "M-WS1")  # uses F01 (shared) + F02 (new)
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM verify_field_loop WHERE version=1"
    ).fetchone()["n"] == 5
    assert conn.execute(
        "SELECT loop_codes_json FROM verify_field_loop WHERE version=1 AND field_code='F01'"
    ).fetchone()["loop_codes_json"] == json.dumps(["C01", "C02"])
    materials.materialize_version(conn, 1)
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM verify_field_loop WHERE version=1"
    ).fetchone()["n"] == 7


def test_index_lists_all_version_metrics_without_snapshot_payload(material_conn):
    row = material_conn.execute(
        "SELECT metric_codes_json, metric_count, material_state FROM verify_version_index WHERE version=1"
    ).fetchone()
    codes = json.loads(row["metric_codes_json"])
    assert codes == ["M-BAL", "M-PEAK", "M-TIE", "M-WS1", "M-WS2", "M-WS3"]
    assert row["metric_count"] == 6
    assert row["material_state"] == "ready"


# ---------------------------------------------------------------------------
# Fast path correctness / SQL footprint / 404 semantics
# ---------------------------------------------------------------------------

def test_prepared_fast_path_values_and_itemized_contributions(material_conn):
    resp = service.verify_formula(material_conn, DAY_VALUES, version=1, metric_code="M-BAL")
    assert resp["version"] == 1
    assert resp["all_equal"] is True
    assert resp["material"]["source"] == "prepared"
    assert resp["material"]["field_loop_rows"] == 4
    check = resp["checks"][0]
    assert check["metric_code"] == "M-BAL"
    assert check["caliber_value"] == "60"
    assert check["formula_value"] == "60"
    assert {t["field_code"]: t["contribution"] for t in check["term_values"]} == {
        "F01": "17",
        "F03": "31",
        "F05": "43",
        "F10": "-31",
    }
    assert {t["field_code"]: t["field_value"] for t in check["term_values"]} == {
        "F01": "17",
        "F03": "31",
        "F05": "43",
        "F10": "31",
    }


def test_fast_path_executes_only_material_queries(material_conn):
    sqls: list[str] = []
    material_conn.set_trace_callback(lambda statement: sqls.append(statement))
    try:
        resp = service.verify_formula(material_conn, DAY_VALUES, version=1, metric_code="M-BAL")
    finally:
        material_conn.set_trace_callback(None)
    assert resp["material"]["source"] == "prepared"
    joined = "\n".join(sqls).lower()
    # No whole-snapshot JSON column and no live catalog relations are read.
    assert "snapshot_json" not in joined
    assert "field_loops" not in joined
    assert "metric_loops" not in joined
    assert "from fields" not in joined
    assert "from metrics" not in joined
    assert "from loops" not in joined
    # The version+index join plus metric and field material reads are the
    # whole footprint (three narrow SQL statements).
    assert any("verify_version_index" in s for s in sqls)
    assert any("verify_metric_material" in s for s in sqls)
    assert any("verify_field_loop" in s for s in sqls)
    assert len(sqls) == 3


def test_absent_metric_and_version_404_from_index_without_snapshot(api_client, monkeypatch):
    def forbidden_snapshot(*_args, **_kwargs):
        raise AssertionError("get_version_snapshot must not be called on the prepared fast path")

    monkeypatch.setattr(service, "get_version_snapshot", forbidden_snapshot)

    r = api_client.post(
        "/api/v1/verify/formula",
        json={"version": 1, "metric_code": "M-NOPE", "loop_values": {"C01": 1}},
    )
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "metric_not_in_version"
    assert "M-NOPE" in r.json()["error"]["message"]

    r2 = api_client.post(
        "/api/v1/verify/formula",
        json={"version": 99, "metric_code": "M-BAL", "loop_values": {"C01": 1}},
    )
    assert r2.status_code == 404
    assert r2.json()["error"]["code"] == "version_not_found"


# ---------------------------------------------------------------------------
# Parity with the same-version full recompute (all metrics, both versions)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("payload", [
    DAY_VALUES,
    {  # sparse: most loops missing -> must count as zero
        "C01": 3, "C02": -2, "C04": 5, "C07": 11,
    },
    {  # exact rational / decimal inputs
        "C01": "1/2", "C02": "1/4", "C04": "0.5", "C05": "2",
        "C07": "-3/2", "C08": "1.5", "C10": 7,
    },
    {f"C{i:02d}": random.Random(i).randint(-999, 999) for i in range(1, 11)},
])
def test_single_metric_fast_checks_equal_full_recompute(api_client, payload):
    # Publish v2 via the good batch (materials for v2 are warmed at apply).
    r = api_client.post("/api/v1/switch-requests", json={"field_ids": GOOD_BATCH})
    assert r.status_code == 201, r.text
    assert r.json()["version"] == 2

    for version in (1, 2):
        snapshot = api_client.get(f"/api/v1/supply-list/versions/{version}").json()
        metric_codes = [m["code"] for m in snapshot["metrics"]]
        full = _all_checks(api_client, version, payload)
        for code in metric_codes:
            single = api_client.post(
                "/api/v1/verify/formula",
                json={"version": version, "metric_code": code, "loop_values": payload},
            )
            assert single.status_code == 200, single.text
            body = single.json()
            assert body["version"] == version
            assert body["material"]["source"] == "prepared", body["material"]
            check = body["checks"][0]
            # Exact equality of every value and every itemized contribution.
            assert check == full[code], (version, code, check, full[code])
            assert body["all_equal"] == full[code]["equal"]


def test_full_verify_without_metric_keeps_original_envelope(api_client):
    r = api_client.post("/api/v1/verify/formula", json={"version": 1, "loop_values": DAY_VALUES})
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {"version", "all_equal", "loop_values", "checks"}
    assert len(body["checks"]) == 6
    assert body["version"] == 1


# ---------------------------------------------------------------------------
# Fallback when preparation is incomplete / write failed, then retry
# ---------------------------------------------------------------------------

def test_missing_metric_row_falls_back_and_lazy_repairs(material_conn):
    conn = material_conn
    conn.execute("DELETE FROM verify_metric_material WHERE version=1 AND metric_code='M-BAL'")
    conn.commit()

    resp = service.verify_formula(conn, DAY_VALUES, version=1, metric_code="M-BAL")
    assert resp["checks"][0]["formula_value"] == "60"
    assert resp["material"]["source"] == "snapshot_fallback"
    assert resp["material"]["prepared"] is True
    assert conn.execute(
        "SELECT 1 FROM verify_metric_material WHERE version=1 AND metric_code='M-BAL'"
    ).fetchone() is not None

    again = service.verify_formula(conn, DAY_VALUES, version=1, metric_code="M-BAL")
    assert again["material"]["source"] == "prepared"


def test_missing_index_falls_back_and_rebuilds_directory(material_conn):
    conn = material_conn
    conn.execute("DELETE FROM verify_version_index WHERE version=1")
    conn.commit()

    resp = service.verify_formula(conn, DAY_VALUES, version=1, metric_code="M-TIE")
    # M-TIE caliber = C02+C05+C08 = 7+11+13 = 31.
    assert resp["checks"][0]["caliber_value"] == "31"
    assert resp["checks"][0]["formula_value"] == "31"
    assert resp["material"]["source"] == "snapshot_fallback"
    index = conn.execute("SELECT metric_codes_json FROM verify_version_index WHERE version=1").fetchone()
    assert index is not None
    assert "M-TIE" in json.loads(index["metric_codes_json"])

    again = service.verify_formula(conn, DAY_VALUES, version=1, metric_code="M-TIE")
    assert again["material"]["source"] == "prepared"


def test_missing_used_field_loop_row_triggers_fallback_and_repair(material_conn):
    conn = material_conn
    conn.execute("DELETE FROM verify_field_loop WHERE version=1 AND field_code='F10'")
    conn.commit()

    resp = service.verify_formula(conn, DAY_VALUES, version=1, metric_code="M-BAL")
    assert resp["checks"][0]["formula_value"] == "60"
    assert resp["material"]["source"] == "snapshot_fallback"
    assert conn.execute(
        "SELECT 1 FROM verify_field_loop WHERE version=1 AND field_code='F10'"
    ).fetchone() is not None

    again = service.verify_formula(conn, DAY_VALUES, version=1, metric_code="M-BAL")
    assert again["material"]["source"] == "prepared"
    assert again["material"]["field_loop_rows"] == 4


def test_prepare_write_failure_still_verifies_and_retry_succeeds(material_conn, monkeypatch):
    conn = material_conn
    conn.execute("DELETE FROM verify_metric_material WHERE version=1 AND metric_code='M-BAL'")
    conn.commit()

    def boom(*_args, **_kwargs):
        raise OSError("simulated disk write failure")

    monkeypatch.setattr(materials, "prepare_metric_from_snapshot", boom)
    resp = service.verify_formula(conn, DAY_VALUES, version=1, metric_code="M-BAL")
    # Verification still succeeds from the original snapshot.
    assert resp["checks"][0]["formula_value"] == "60"
    assert resp["material"]["source"] == "snapshot_fallback"
    assert resp["material"]["prepared"] is False
    assert "disk write failure" in resp["material"]["error"]

    # Explicit retry (real writer) repairs the material.
    summary = materials.prepare_metric(conn, 1, "M-BAL")
    assert summary["metrics_written"] == 1
    again = service.verify_formula(conn, DAY_VALUES, version=1, metric_code="M-BAL")
    assert again["material"]["source"] == "prepared"
    assert again["checks"][0]["formula_value"] == "60"

    # The prepare request dispatcher maps unexpected write errors to the
    # standard CatalogError envelope (retryable by the caller).
    monkeypatch.setattr(materials, "_write_materials", boom)
    with pytest.raises(service.CatalogError) as excinfo:
        materials.prepare_request(conn, 1, "M-BAL")
    assert excinfo.value.status_code == 500
    assert excinfo.value.code == "material_prepare_failed"


# ---------------------------------------------------------------------------
# HTTP prepare/status endpoints + restart persistence
# ---------------------------------------------------------------------------

def test_materials_status_and_prepare_endpoints(api_client):
    r = api_client.get("/api/v1/verify/materials")
    assert r.status_code == 200, r.text
    body = r.json()
    v1 = next(v for v in body["versions"] if v["version"] == 1)
    assert v1["metric_count"] == 6
    assert v1["metric_materials_ready"] == 6
    assert v1["field_loop_rows"] == 7
    assert all(m["material_ready"] for m in v1["metrics"])

    r = api_client.post("/api/v1/verify/materials/prepare", json={})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert r.json()["mode"] == "all"
    assert r.json()["errors"] == []

    r = api_client.post(
        "/api/v1/verify/materials/prepare", json={"version": 1, "metric_code": "M-BAL"}
    )
    assert r.status_code == 200, r.text
    prep = r.json()
    assert prep["ok"] is True and prep["mode"] == "metric"
    assert prep["metric_code"] == "M-BAL" and prep["metrics_written"] == 1

    assert api_client.post(
        "/api/v1/verify/materials/prepare", json={"version": 1, "metric_code": "NOPE"}
    ).status_code == 404
    assert api_client.post("/api/v1/verify/materials/prepare", json={"version": 99}).status_code == 404
    assert api_client.get("/api/v1/verify/materials", params={"version": 99}).status_code == 404

    # metric_code without version is a client error, not an all-versions prep.
    r = api_client.post("/api/v1/verify/materials/prepare", json={"metric_code": "M-BAL"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "metric_code_requires_version"


def test_material_persists_across_new_connection_and_restart(tmp_path, monkeypatch):
    db_path = tmp_path / "restart-energy.db"
    db.set_db_path(db_path)
    monkeypatch.setenv("ENABLE_DEMO_ADMIN", "1")
    conn = db.init_db()
    seed_demo(conn)
    conn.close()

    # Simulate process restart: brand-new connection to the same SQLite file.
    reopened = db.connect()
    try:
        resp = service.verify_formula(reopened, DAY_VALUES, version=1, metric_code="M-BAL")
        assert resp["material"]["source"] == "prepared"
        assert resp["checks"][0]["formula_value"] == "60"
    finally:
        reopened.close()

    # And a fresh ASGI client (lifespan startup re-runs material ensure).
    with TestClient(app) as restarted:
        r = restarted.post(
            "/api/v1/verify/formula",
            json={"version": 1, "metric_code": "M-BAL", "loop_values": DAY_VALUES},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["material"]["source"] == "prepared"
        assert body["checks"][0]["caliber_value"] == "60"

    db.set_db_path(tmp_path.parent / "default-restore.db")


# ---------------------------------------------------------------------------
# No-formula metric keeps the original rule through the material path
# ---------------------------------------------------------------------------

def test_no_formula_metric_uses_original_rule_from_material(fresh_client):
    c = fresh_client
    for code, name in [("L1", "回路1"), ("L2", "回路2")]:
        assert c.post("/api/v1/loops", json={"code": code, "name": name}).status_code == 201
    assert c.post("/api/v1/fields", json={
        "code": "FA", "name": "字段A", "arrival_utc": "01:00:00", "loop_codes": ["L1"]
    }).status_code == 201
    assert c.post("/api/v1/metrics", json={
        "code": "MX", "name": "无公式指标", "deadline_utc": "03:00:00", "loop_codes": ["L1", "L2"]
    }).status_code == 201

    # First supply-list query publishes baseline v1; baseline material hook
    # stores MX with formula_json = NULL (FA={L1} cannot span {L1,L2}).
    snap = c.get("/api/v1/supply-list").json()
    assert snap["version"] == 1
    mx = next(m for m in snap["metrics"] if m["code"] == "MX")
    assert mx["formula"] is None

    r = c.post("/api/v1/verify/formula", json={
        "version": 1, "metric_code": "MX", "loop_values": {"L1": 5, "L2": 7}
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["all_equal"] is False
    assert body["material"]["source"] == "prepared"
    check = body["checks"][0]
    assert check == {
        "metric_code": "MX",
        "equal": False,
        "reason": "no_formula",
        "caliber_value": "12",
        "formula_value": None,
    }

    # Missing loop counts as zero.
    r2 = c.post("/api/v1/verify/formula", json={
        "version": 1, "metric_code": "MX", "loop_values": {"L1": 5}
    })
    assert r2.json()["checks"][0]["caliber_value"] == "5"

    # Full recompute agrees item-for-item.
    full = c.post("/api/v1/verify/formula", json={
        "version": 1, "loop_values": {"L1": 5, "L2": 7}
    }).json()
    full_mx = next(ch for ch in full["checks"] if ch["metric_code"] == "MX")
    assert full_mx == check

    # Directory-based 404 still works for this custom version.
    r3 = c.post("/api/v1/verify/formula", json={
        "version": 1, "metric_code": "MX-NOPE", "loop_values": {"L1": 1}
    })
    assert r3.status_code == 404
    assert r3.json()["error"]["code"] == "metric_not_in_version"

"""End-to-end API tests for registration, preview, apply, versions, verify."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import db
from app.main import app


GOOD_BATCH = ["F07", "F08", "F09", "F11", "F12"]
TIMING_BAD_BATCH = ["F01", "F03"]
CRITICAL_TIE = ["F10"]


def test_health_and_catalog(api_client):
    r = api_client.get("/api/v1/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["catalog_version"] == 1
    assert body["counts"]["fields"] == 12
    assert body["counts"]["metrics"] == 6
    assert body["counts"]["loops"] == 10

    cat = api_client.get("/api/v1/catalog").json()
    assert {f["code"] for f in cat["fields"]} == {f"F{i:02d}" for i in range(1, 13)}
    f10 = next(f for f in cat["fields"] if f["code"] == "F10")
    assert f10["arrival_utc"] == "03:20:00"
    assert f10["loop_codes"] == ["C02", "C05", "C08"]


def test_v1_supply_list_has_exact_minimax_formulas_and_instants(api_client):
    r = api_client.get("/api/v1/supply-list", params={"biz_date": "2026-12-03"})
    assert r.status_code == 200
    snap = r.json()
    assert snap["version"] == 1
    assert snap["timezone"] == "UTC"
    assert len(snap["fields"]) == 12
    by_metric = {m["code"]: m for m in snap["metrics"]}

    mbal = by_metric["M-BAL"]
    assert mbal["on_time"] is True
    terms = {t["field_code"]: t["coefficient"] for t in mbal["formula"]["terms"]}
    assert terms == {"F01": "1", "F03": "1", "F05": "1", "F10": "-1"}
    assert mbal["formula"]["earliest_start_utc"] == "03:20:00"
    # biz date 2026-12-03 -> "next day" is 2026-12-04 UTC.
    assert mbal["formula"]["earliest_start_instant_utc"] == "2026-12-04T03:20:00Z"
    assert mbal["formula"]["deadline_instant_utc"] == "2026-12-04T03:30:00Z"

    mpeak = by_metric["M-PEAK"]
    assert {t["field_code"]: t["coefficient"] for t in mpeak["formula"]["terms"]} == {
        "F01": "1",
        "F03": "1",
    }
    assert mpeak["formula"]["earliest_start_utc"] == "01:20:00"


def test_supply_list_defaults_to_today_utc_instant(api_client):
    from datetime import datetime, timedelta, timezone

    r = api_client.get("/api/v1/supply-list")
    assert r.status_code == 200
    mbal = next(m for m in r.json()["metrics"] if m["code"] == "M-BAL")
    instant = mbal["formula"]["earliest_start_instant_utc"]
    # Default business date = today UTC; the clock is on the following UTC day.
    expected_day = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
    assert instant.startswith(f"{expected_day}T03:20:00Z"), instant


def test_preview_timing_block_is_observed_without_state_change(api_client):
    r = api_client.post("/api/v1/switch-previews", json={"field_ids": TIMING_BAD_BATCH})
    assert r.status_code == 200
    ev = r.json()
    assert ev["effective"] is False
    assert ev["counts"]["blocked_metrics"] == 1
    blocked = ev["blocked_metrics"][0]
    assert blocked["code"] == "M-PEAK"
    assert blocked["blocked_reason"] == "deadline_exceeded"
    assert blocked["earliest_start_utc"] == "02:20:00"
    assert blocked["deadline_utc"] == "02:00:00"
    terms = {t["field_code"]: t["coefficient"] for t in blocked["formula"]["terms"]}
    assert terms == {"F02": "-1", "F04": "-1", "F07": "1", "F08": "1"}

    # Preview must not change anything.
    health = api_client.get("/api/v1/health").json()
    assert health["catalog_version"] == 1
    cat = api_client.get("/api/v1/catalog").json()
    assert all(f["status"] == "active" for f in cat["fields"])


def test_submit_blocked_batch_returns_409_and_keeps_original_list(api_client):
    r = api_client.post(
        "/api/v1/switch-requests",
        json={"field_ids": TIMING_BAD_BATCH, "note": "should be rejected"},
    )
    assert r.status_code == 409
    body = r.json()
    assert body["applied"] is False
    assert body["request_id"] >= 1
    assert {m["code"] for m in body["evaluation"]["blocked_metrics"]} == {"M-PEAK"}

    # Original version and field statuses untouched.
    assert api_client.get("/api/v1/supply-list").json()["version"] == 1
    cat = api_client.get("/api/v1/catalog").json()
    statuses = {f["code"]: f["status"] for f in cat["fields"]}
    assert statuses["F01"] == "active" and statuses["F03"] == "active"

    history = api_client.get("/api/v1/switch-requests").json()["requests"]
    assert len(history) == 1
    assert history[0]["status"] == "blocked"
    assert history[0]["field_ids"] == TIMING_BAD_BATCH


def test_submit_good_batch_applies_and_publishes_version_2(api_client):
    r = api_client.post(
        "/api/v1/switch-requests",
        json={"field_ids": GOOD_BATCH, "note": "停收后期总表与抽测表"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["applied"] is True
    assert body["version"] == 2

    health = api_client.get("/api/v1/health").json()
    assert health["catalog_version"] == 2
    assert health["counts"]["stopped_fields"] == 5
    assert health["counts"]["active_fields"] == 7

    latest = api_client.get("/api/v1/supply-list").json()
    assert latest["version"] == 2
    assert [f["code"] for f in latest["fields"]] == ["F01", "F02", "F03", "F04", "F05", "F06", "F10"]
    by_metric = {m["code"]: m for m in latest["metrics"]}
    assert all(m["on_time"] for m in latest["metrics"])
    mbal = by_metric["M-BAL"]
    assert {t["field_code"]: t["coefficient"] for t in mbal["formula"]["terms"]} == {
        "F01": "1",
        "F03": "1",
        "F05": "1",
        "F10": "-1",
    }
    assert mbal["formula"]["earliest_start_utc"] == "03:20:00"

    # Version history keeps the original v1 list/formulas ("同一版" pinning).
    versions = api_client.get("/api/v1/supply-list/versions").json()["versions"]
    assert [v["version"] for v in versions] == [1, 2]
    v1 = api_client.get("/api/v1/supply-list/versions/1").json()
    assert len(v1["fields"]) == 12
    assert {m["code"] for m in v1["metrics"]} == {m["code"] for m in latest["metrics"]}

    req = api_client.get(f"/api/v1/switch-requests/{body['request_id']}").json()
    assert req["status"] == "applied"
    assert req["catalog_version_after"] == 2


def test_already_stopped_fields_are_excluded_from_later_checks(api_client):
    # Apply the good batch first.
    r = api_client.post("/api/v1/switch-requests", json={"field_ids": GOOD_BATCH})
    assert r.status_code == 201

    # Stopping the critical tie field now blocks M-TIE and M-BAL; the stopped
    # F07/F08/F09/F11/F12 must NOT be available as substitutes.
    r = api_client.post("/api/v1/switch-previews", json={"field_ids": CRITICAL_TIE})
    assert r.status_code == 200
    ev = r.json()
    assert ev["effective"] is False
    blocked = {b["code"]: b["blocked_reason"] for b in ev["blocked_metrics"]}
    assert blocked == {"M-TIE": "no_exact_formula", "M-BAL": "no_exact_formula"}
    # Unaffected metrics still use only active early fields.
    ws1 = next(m for m in ev["metrics"] if m["code"] == "M-WS1")
    assert {t["field_code"] for t in ws1["formula"]["terms"]} == {"F01", "F02"}

    # Submitting an already-stopped field is a clear 409, no state change.
    r2 = api_client.post("/api/v1/switch-requests", json={"field_ids": ["F07"]})
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "fields_already_stopped"
    assert api_client.get("/api/v1/health").json()["catalog_version"] == 2


def test_unknown_field_rejected(api_client):
    r = api_client.post("/api/v1/switch-previews", json={"field_ids": ["F99"]})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "unknown_field_ids"
    assert r.json()["error"]["details"]["unknown_field_ids"] == ["F99"]


def test_version_not_found(api_client):
    assert api_client.get("/api/v1/supply-list/versions/99").status_code == 404


def test_verify_formula_exact_numeric_equality(api_client):
    # After the good switch, check M-BAL with hand-picked loop values.
    api_client.post("/api/v1/switch-requests", json={"field_ids": GOOD_BATCH})
    values = {f"C{i:02d}": 0 for i in range(1, 11)}
    values.update({"C01": 10, "C04": 20, "C07": 30, "C02": 7, "C05": 11, "C08": 13})
    r = api_client.post(
        "/api/v1/verify/formula",
        json={"metric_code": "M-BAL", "loop_values": values},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["all_equal"] is True
    check = body["checks"][0]
    # Caliber M-BAL = C01+C04+C07 = 60 (overlapping partners are NOT in caliber).
    assert check["caliber_value"] == "60"
    assert check["formula_value"] == "60"
    # Formula: F01=(C01+C02)=17, F03=(C04+C05)=31, F05=(C07+C08)=43,
    # F10=(C02+C05+C08)=31 with coefficient -1 -> 17+31+43-31 = 60.
    contrib = {t["field_code"]: t["contribution"] for t in check["term_values"]}
    assert contrib == {"F01": "17", "F03": "31", "F05": "43", "F10": "-31"}


def test_random_check_all_formulas_match_for_arbitrary_values(api_client):
    r = api_client.post("/api/v1/verify/random-check", json={"iterations": 300, "seed": 123})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["all_equal"] is True
    assert body["total_equal_checks"] == 300 * 6
    assert body["failures"] == []


def test_registration_endpoints_and_baseline_on_fresh_db(fresh_client):
    c = fresh_client
    # Register loops first.
    for code, name in [("L1", "回路1"), ("L2", "回路2"), ("L3", "回路3")]:
        r = c.post("/api/v1/loops", json={"code": code, "name": name})
        assert r.status_code == 201, r.text

    # Bad clock and unknown loop are validated.
    r = c.post(
        "/api/v1/fields",
        json={"code": "FA", "name": "字段A", "arrival_utc": "25:00:00", "loop_codes": ["L1"]},
    )
    assert r.status_code == 422
    r = c.post(
        "/api/v1/fields",
        json={"code": "FA", "name": "字段A", "arrival_utc": "01:00", "loop_codes": ["LX"]},
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "unknown_loop_codes"

    assert c.post(
        "/api/v1/fields",
        json={"code": "FA", "name": "字段A", "arrival_utc": "01:00", "loop_codes": ["L1", "L2"]},
    ).status_code == 201
    assert c.post(
        "/api/v1/fields",
        json={"code": "FB", "name": "字段B", "arrival_utc": "02:00", "loop_codes": ["L3"]},
    ).status_code == 201
    assert c.post(
        "/api/v1/metrics",
        json={"code": "MX", "name": "指标X", "deadline_utc": "03:00", "loop_codes": ["L1", "L2", "L3"]},
    ).status_code == 201

    # Baseline v1 is auto-published on first supply query.
    snap = c.get("/api/v1/supply-list").json()
    assert snap["version"] == 1
    mx = next(m for m in snap["metrics"] if m["code"] == "MX")
    assert {t["field_code"]: t["coefficient"] for t in mx["formula"]["terms"]} == {
        "FA": "1",
        "FB": "1",
    }
    assert mx["formula"]["earliest_start_utc"] == "02:00:00"

    # Stopping FA forces MX onto FB alone? MX={L1,L2,L3}; FB={L3} cannot cover
    # L1,L2 -> blocked no_exact_formula.
    r = c.post("/api/v1/switch-previews", json={"field_ids": ["FA"]})
    assert r.json()["effective"] is False
    assert r.json()["blocked_metrics"][0]["blocked_reason"] == "no_exact_formula"

    # Stopping FB is safe (MX = FA + FB uses FA@01:00 + FB@02:00; after FB
    # removal FA={L1,L2} misses L3 -> actually blocked too). Stop nothing?
    # Instead stop... both needed; verify a valid apply: register FC equal MX
    # with late arrival but within deadline, then stop FA/FB? Keep simple:
    # duplicate registration is 409.
    assert c.post("/api/v1/fields", json={
        "code": "FA", "name": "dup", "arrival_utc": "01:00", "loop_codes": ["L1"]
    }).status_code == 409


def test_demo_reset_admin_endpoint(api_client):
    r = api_client.post("/api/v1/admin/reset-demo")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reset"] is True
    assert body["catalog"]["counts"]["fields"] == 12
    assert api_client.get("/api/v1/supply-list").json()["version"] == 1


def test_reset_admin_disabled_without_env(tmp_path, monkeypatch):
    db.set_db_path(tmp_path / "noadmin.db")
    monkeypatch.setenv("AUTO_SEED", "0")
    monkeypatch.delenv("ENABLE_DEMO_ADMIN", raising=False)
    db.init_db().close()
    with TestClient(app) as client:
        r = client.post("/api/v1/admin/reset-demo")
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "admin_disabled"

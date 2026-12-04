#!/usr/bin/env python3
"""Dependency-free self-check of the switching math and state machine.

Runs entirely against a temporary SQLite database using only the standard
library plus the ``app`` package.  It replays the full demo scenario and
throws random exact-value checks at every published formula.

Usage:
    python3 scripts/selfcheck.py
Exit code 0 means every assertion passed.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app import db, service  # noqa: E402
from app.seed import seed_demo  # noqa: E402


def main() -> int:
    tmp_dir = tempfile.mkdtemp(prefix="energy-selfcheck-")
    db.set_db_path(Path(tmp_dir) / "selfcheck.db")
    conn = db.init_db()
    seed_demo(conn)

    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        status = "PASS" if condition else "FAIL"
        print(f"[{status}] {name}" + (f" -- {detail}" if detail and not condition else ""))
        if not condition:
            failures.append(name)

    # --- Scenario 1: timing block -----------------------------------------
    ev1 = service.evaluate_proposal(conn, ["F01", "F03"])
    check("S1 verdict blocked", ev1["effective"] is False)
    blocked1 = {m["code"]: m for m in ev1["blocked_metrics"]}
    check("S1 only M-PEAK blocked", set(blocked1) == {"M-PEAK"}, str(set(blocked1)))
    mp = blocked1.get("M-PEAK", {})
    check("S1 reason deadline_exceeded", mp.get("blocked_reason") == "deadline_exceeded")
    check("S1 earliest 02:20 > cutoff 02:00", mp.get("earliest_start_seconds") == 8400)
    terms1 = {t["field_code"]: t["coefficient"] for t in (mp.get("formula") or {}).get("terms", [])}
    check(
        "S1 alternative coefficients exact",
        terms1 == {"F02": "-1", "F04": "-1", "F07": "1", "F08": "1"},
        str(terms1),
    )

    # A blocked submission must not change versions or field statuses.
    rejected = service.submit_switch(conn, ["F01", "F03"], note="selfcheck rejected")
    check("S1 submit returns applied=False", rejected["applied"] is False)
    check("S1 version stays 1", service._latest_version_number(conn) == 1)
    active = {f["code"]: f["status"] for f in service.list_fields(conn)}
    check("S1 fields still active", active["F01"] == "active" and active["F03"] == "active")

    # --- Scenario 2: good batch applies -----------------------------------
    good = ["F07", "F08", "F09", "F11", "F12"]
    ev2 = service.evaluate_proposal(conn, good)
    check("S2 preview all on time", ev2["effective"] is True, str(ev2["counts"]))
    applied = service.submit_switch(conn, good, note="selfcheck good batch")
    check("S2 submit applied v2", applied["applied"] and applied["version"] == 2)
    v2 = service.get_version_snapshot(conn, 2)
    check(
        "S2 v2 supply list is the 7 remaining fields",
        [f["code"] for f in v2["fields"]] == ["F01", "F02", "F03", "F04", "F05", "F06", "F10"],
        str([f["code"] for f in v2["fields"]]),
    )
    mbal = next(m for m in v2["metrics"] if m["code"] == "M-BAL")
    terms2 = {t["field_code"]: t["coefficient"] for t in mbal["formula"]["terms"]}
    check(
        "S2 M-BAL exact replacement F01+F03+F05-F10",
        terms2 == {"F01": "1", "F03": "1", "F05": "1", "F10": "-1"},
        str(terms2),
    )
    check("S2 M-BAL earliest 03:20 <= 03:30", mbal["formula"]["earliest_start_seconds"] == 12000 and mbal["on_time"])

    # --- Scenario 3: stopped fields excluded; F10 removal is hard block ---
    ev3 = service.evaluate_proposal(conn, ["F10"])
    blocked3 = {m["code"]: m["blocked_reason"] for m in ev3["blocked_metrics"]}
    check(
        "S3 F10 stop blocks M-TIE + M-BAL with no formula",
        blocked3 == {"M-TIE": "no_exact_formula", "M-BAL": "no_exact_formula"},
        str(blocked3),
    )
    try:
        service.validate_proposal(conn, ["F07"])
        check("S3 already-stopped F07 rejected", False, "no error raised")
    except service.CatalogError as exc:
        check("S3 already-stopped F07 -> 409 fields_already_stopped",
              exc.status_code == 409 and exc.code == "fields_already_stopped", str(exc))

    # --- Exact randomized equality on both versions -----------------------
    rc1 = service.random_check(conn, iterations=300, seed=11, version=1)
    check("RAND v1 1800 exact checks equal", rc1["all_equal"] and rc1["total_equal_checks"] == 1800,
          str(rc1["failures"][:1]))
    rc2 = service.random_check(conn, iterations=300, seed=22, version=2)
    check("RAND v2 1800 exact checks equal", rc2["all_equal"] and rc2["total_equal_checks"] == 1800,
          str(rc2["failures"][:1]))

    # --- Pinned v1 snapshot is immutable -----------------------------------
    v1 = service.get_version_snapshot(conn, 1)
    check("PIN v1 still lists 12 fields", len(v1["fields"]) == 12)
    check("VERSIONS list has 1,2", [v["version"] for v in service.list_versions(conn)] == [1, 2])

    conn.close()
    print()
    if failures:
        print(f"SELFCHECK FAILED: {len(failures)} assertion(s): {failures}")
        return 1
    print("SELFCHECK OK: all scenario and exact-equality assertions passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

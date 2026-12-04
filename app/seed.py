"""Demo catalog + idempotent seeding.

The dataset is designed to exercise every branch of the switching verdict:

* F01..F06 are early sub-meters over disjoint loop blocks (01:00-01:50 UTC).
* F07..F09 are the three workshop total meters (02:10-02:30).
* F10 is a late cross-zone tie meter (03:20) whose incidence vector splits
  several blocks; two metrics depend on it with a forced ``-1`` coefficient.
* F11 is an overlapping balance spot-check meter (04:10).
* F12 is the plant incoming total (05:30), exactly F01+...+F06.

Scenarios used by scripts/trial_switch.py:
  1. stop {F01,F03}  -> M-PEAK still has a formula but earliest start 02:20
                        > its 02:00 cutoff  => blocked (deadline_exceeded).
  2. stop {F07,F08,F09,F11,F12} -> every metric keeps an exact on-time
                        formula (M-BAL becomes F01+F03+F05-F10) => applied v2.
  3. after v2, try stopping F10 -> M-TIE and M-BAL lose all exact formulas
                        (already-stopped F07/F08/F09/F11/F12 are excluded)
                        => blocked (no_exact_formula).
"""

from __future__ import annotations

import argparse
import sqlite3

from . import service
from .db import init_db, reset_database_file

DEMO_LOOPS: list[tuple[str, str]] = [
    ("C01", "一车间·回路01"),
    ("C02", "一车间·回路02"),
    ("C03", "一车间·回路03"),
    ("C04", "二车间·回路01"),
    ("C05", "二车间·回路02"),
    ("C06", "二车间·回路03"),
    ("C07", "三车间·回路01"),
    ("C08", "三车间·回路02"),
    ("C09", "三车间·回路03"),
    ("C10", "三车间·回路04"),
]

DEMO_FIELDS: list[dict] = [
    {"code": "F01", "name": "一车间分表·甲", "arrival_utc": "01:00:00", "loops": ["C01", "C02"]},
    {"code": "F02", "name": "一车间分表·乙", "arrival_utc": "01:10:00", "loops": ["C03"]},
    {"code": "F03", "name": "二车间分表·甲", "arrival_utc": "01:20:00", "loops": ["C04", "C05"]},
    {"code": "F04", "name": "二车间分表·乙", "arrival_utc": "01:30:00", "loops": ["C06"]},
    {"code": "F05", "name": "三车间分表·甲", "arrival_utc": "01:40:00", "loops": ["C07", "C08"]},
    {"code": "F06", "name": "三车间分表·乙", "arrival_utc": "01:50:00", "loops": ["C09", "C10"]},
    {"code": "F07", "name": "一车间总表", "arrival_utc": "02:10:00", "loops": ["C01", "C02", "C03"]},
    {"code": "F08", "name": "二车间总表", "arrival_utc": "02:20:00", "loops": ["C04", "C05", "C06"]},
    {"code": "F09", "name": "三车间总表", "arrival_utc": "02:30:00", "loops": ["C07", "C08", "C09", "C10"]},
    {"code": "F10", "name": "跨区联络表", "arrival_utc": "03:20:00", "loops": ["C02", "C05", "C08"]},
    {"code": "F11", "name": "平衡抽测表", "arrival_utc": "04:10:00", "loops": ["C01", "C04", "C07", "C10"]},
    {"code": "F12", "name": "全厂进线总表", "arrival_utc": "05:30:00", "loops": [f"C{i:02d}" for i in range(1, 11)]},
]

DEMO_METRICS: list[dict] = [
    {"code": "M-WS1", "name": "一车间日结电量", "deadline_utc": "03:00:00", "loops": ["C01", "C02", "C03"]},
    {"code": "M-WS2", "name": "二车间日结电量", "deadline_utc": "03:00:00", "loops": ["C04", "C05", "C06"]},
    {"code": "M-WS3", "name": "三车间日结电量", "deadline_utc": "03:00:00", "loops": ["C07", "C08", "C09", "C10"]},
    {"code": "M-TIE", "name": "联络回路日结电量", "deadline_utc": "03:30:00", "loops": ["C02", "C05", "C08"]},
    {"code": "M-BAL", "name": "跨车间平衡日结电量", "deadline_utc": "03:30:00", "loops": ["C01", "C04", "C07"]},
    {"code": "M-PEAK", "name": "负荷抽测日结电量", "deadline_utc": "02:00:00", "loops": ["C01", "C02", "C04", "C05"]},
]


def seed_demo(conn: sqlite3.Connection) -> dict[str, int]:
    """Insert the demo catalog (idempotent). Returns inserted counts."""
    existing_loops = {r["code"] for r in conn.execute("SELECT code FROM loops")}
    loops_added = 0
    for position, (code, name) in enumerate(DEMO_LOOPS):
        if code not in existing_loops:
            conn.execute(
                "INSERT INTO loops (code, name, sort_order) VALUES (?, ?, ?)",
                (code, name, position),
            )
            loops_added += 1

    fields_added = 0
    for field in DEMO_FIELDS:
        exists = conn.execute("SELECT 1 FROM fields WHERE code = ?", (field["code"],)).fetchone()
        if exists:
            continue
        service.register_field(conn, field["code"], field["name"], field["arrival_utc"], field["loops"])
        fields_added += 1

    metrics_added = 0
    for metric in DEMO_METRICS:
        exists = conn.execute("SELECT 1 FROM metrics WHERE code = ?", (metric["code"],)).fetchone()
        if exists:
            continue
        service.register_metric(conn, metric["code"], metric["name"], metric["deadline_utc"], metric["loops"])
        metrics_added += 1

    conn.commit()
    service.ensure_baseline_version(conn)
    return {"loops_added": loops_added, "fields_added": fields_added, "metrics_added": metrics_added}


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the energy switching demo catalog")
    parser.add_argument("--reset", action="store_true", help="delete the SQLite file and reseed from scratch")
    args = parser.parse_args()

    if args.reset:
        reset_database_file()
        print(f"reset database: {__import__('app.db', fromlist=['get_db_path']).get_db_path()}")
    conn = init_db()
    try:
        counts = seed_demo(conn)
        overview = service.catalog_overview(conn)
        versions = service.list_versions(conn)
        print("seed complete:", counts)
        print("catalog counts:", overview["counts"])
        print("supply versions:", [(v["version"], v["note"], v["field_count"]) for v in versions])
        # Warm the persisted verify materials for every published version so
        # the version+metric recompute fast path is ready before uvicorn.
        from . import materials

        material_report = materials.ensure_all_versions(conn)
        print(
            "verify materials:",
            {"versions": material_report["versions"], "errors": material_report["errors"]},
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()

"""Persisted per-version / per-metric recompute materials (speed path).

Finance's daily-settlement discrepancy flow posts one day's circuit net
values to ``POST /api/v1/verify/formula`` pinned to a historical
``version`` and one ``metric_code``.  The legacy path loads and parses the
whole immutable ``supply_versions.snapshot_json`` (every field and every
metric formula of the version) and then reads the live catalog tables.

This module maintains a small, SQLite-persisted, version-scoped material
store that lets that request read only:

* the version's frozen metric-code directory (so a metric absent from the
  version yields 404 without touching the snapshot);
* the selected metric's original caliber loop set and exact formula;
* the circuit lists of exactly the fields used by that formula, stored
  normalized as one ``(version, field_code)`` row shared by every metric of
  the same version that references the field -- the stored circuit list
  therefore does not grow with the number of metric references.

Materials are derived data: the published snapshot remains the source of
truth.  Whenever a material row is missing or its write failed,
:func:`app.service.verify_formula` recomputes from the original snapshot and
best-effort (re)builds the material; preparation can always be retried via
``POST /api/v1/verify/materials/prepare`` or ``python -m app.materials``.
"Not prepared yet" is never reported as "metric does not exist".
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from typing import Any

from . import db, service

MATERIAL_SCHEMA_VERSION = 1


class MaterialPrepareError(RuntimeError):
    """The snapshot cannot supply the frozen circuits for a formula field."""


def _now_iso() -> str:
    return service.now_iso()


def _canonical_checksum(payload: Any) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _used_field_codes(formula: dict[str, Any] | None) -> list[str]:
    """Ordered, de-duplicated field codes referenced by a serialized formula."""
    if not formula:
        return []
    return list(dict.fromkeys(term["field_code"] for term in formula.get("terms", [])))


# ---------------------------------------------------------------------------
# Writing materials (the preparation side; allowed to read the whole snapshot)
# ---------------------------------------------------------------------------

def _write_index(conn: sqlite3.Connection, snapshot: dict[str, Any], *, mark_ready: bool) -> None:
    version = int(snapshot["version"])
    codes = [metric["code"] for metric in snapshot.get("metrics", [])]
    now = _now_iso()
    checksum = _canonical_checksum(codes)
    # INSERT OR IGNORE keeps the original prepared_at on re-preparation; the
    # UPDATE below refreshes the directory content/timestamp.
    conn.execute(
        "INSERT OR IGNORE INTO verify_version_index "
        "(version, metric_codes_json, metric_count, checksum, material_state, prepared_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'indexed', ?, ?)",
        (version, json.dumps(codes, ensure_ascii=False), len(codes), checksum, now, now),
    )
    if mark_ready:
        conn.execute(
            "UPDATE verify_version_index SET metric_codes_json=?, metric_count=?, checksum=?, "
            "material_state='ready', updated_at=? WHERE version=?",
            (json.dumps(codes, ensure_ascii=False), len(codes), checksum, now, version),
        )
    else:
        # A single-metric (re)build must not downgrade a fully ready index.
        conn.execute(
            "UPDATE verify_version_index SET metric_codes_json=?, metric_count=?, checksum=?, "
            "updated_at=? WHERE version=? AND material_state='indexed'",
            (json.dumps(codes, ensure_ascii=False), len(codes), checksum, now, version),
        )


def _upsert_metric_material(
    conn: sqlite3.Connection,
    *,
    version: int,
    metric: dict[str, Any],
    now: str,
) -> None:
    caliber_loops = list(metric.get("loop_codes", []))
    formula = metric.get("formula")
    formula_json = json.dumps(formula, ensure_ascii=False) if formula is not None else None
    checksum = _canonical_checksum({"caliber_loops": caliber_loops, "formula": formula})
    conn.execute(
        "INSERT INTO verify_metric_material "
        "(version, metric_code, metric_name, deadline_seconds, caliber_loops_json, formula_json, checksum, prepared_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(version, metric_code) DO UPDATE SET "
        "metric_name=excluded.metric_name, "
        "deadline_seconds=excluded.deadline_seconds, "
        "caliber_loops_json=excluded.caliber_loops_json, "
        "formula_json=excluded.formula_json, "
        "checksum=excluded.checksum, "
        "prepared_at=excluded.prepared_at",
        (
            version,
            metric["code"],
            metric.get("name", ""),
            metric.get("deadline_seconds"),
            json.dumps(caliber_loops, ensure_ascii=False),
            formula_json,
            checksum,
            now,
        ),
    )


def _upsert_field_loop(
    conn: sqlite3.Connection, *, version: int, field_code: str, loop_codes: list[str], now: str
) -> None:
    conn.execute(
        "INSERT INTO verify_field_loop (version, field_code, loop_codes_json, prepared_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(version, field_code) DO UPDATE SET "
        "loop_codes_json=excluded.loop_codes_json, prepared_at=excluded.prepared_at",
        (version, field_code, json.dumps(list(loop_codes), ensure_ascii=False), now),
    )


def _write_materials(
    conn: sqlite3.Connection,
    snapshot: dict[str, Any],
    *,
    only_metric: str | None = None,
) -> dict[str, Any]:
    """Persist index + metric material(s) + normalized field circuit rows.

    Everything for one preparation is committed as a unit; on failure the
    transaction is rolled back so no half-prepared state is visible and the
    caller can fall back to the snapshot and retry.
    """
    version = int(snapshot["version"])
    now = _now_iso()
    fields_by_code = {field["code"]: field for field in snapshot.get("fields", [])}
    all_metrics = snapshot.get("metrics", [])

    if only_metric is not None:
        target = next((metric for metric in all_metrics if metric["code"] == only_metric), None)
        if target is None:
            raise service.CatalogError(
                404, "metric_not_in_version", f"版本 v{version} 中没有指标 {only_metric}"
            )
        targets = [target]
        mark_ready = False
    else:
        targets = list(all_metrics)
        mark_ready = True

    term_reference_count = 0
    try:
        _write_index(conn, snapshot, mark_ready=mark_ready)
        for metric in targets:
            _upsert_metric_material(conn, version=version, metric=metric, now=now)
            formula = metric.get("formula")
            for field_code in _used_field_codes(formula):
                term_reference_count += 1
                field = fields_by_code.get(field_code)
                if field is None:
                    # Impossible for a snapshot-built formula, but never
                    # silently store the wrong circuits.
                    raise MaterialPrepareError(
                        f"v{version} 指标 {metric['code']} 的公式引用字段 {field_code}，"
                        "但该版本快照字段清单中没有此字段回路"
                    )
                _upsert_field_loop(
                    conn,
                    version=version,
                    field_code=field_code,
                    loop_codes=field.get("loop_codes", []),
                    now=now,
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    metric_rows = conn.execute(
        "SELECT COUNT(*) AS n FROM verify_metric_material WHERE version=?", (version,)
    ).fetchone()["n"]
    field_rows = conn.execute(
        "SELECT COUNT(*) AS n FROM verify_field_loop WHERE version=?", (version,)
    ).fetchone()["n"]
    return {
        "version": version,
        "mode": "metric" if only_metric is not None else "version",
        "metric_code": only_metric,
        "metric_count_in_version": len(all_metrics),
        "metrics_written": len(targets),
        "metric_material_rows": int(metric_rows),
        # Distinct (version, field) circuit lists -- the dedup-sensitive count.
        "field_loop_rows": int(field_rows),
        "term_field_references_written": term_reference_count,
        "prepared_at": now,
        "material_schema_version": MATERIAL_SCHEMA_VERSION,
    }


def materialize_version(conn: sqlite3.Connection, version: int) -> dict[str, Any]:
    """(Re)build every metric material and shared field lists for a version."""
    snapshot = service.get_version_snapshot(conn, version)
    return _write_materials(conn, snapshot)


def prepare_metric(conn: sqlite3.Connection, version: int, metric_code: str) -> dict[str, Any]:
    """(Re)build one metric's material from its version snapshot."""
    snapshot = service.get_version_snapshot(conn, version)
    return _write_materials(conn, snapshot, only_metric=metric_code)


def prepare_metric_from_snapshot(
    conn: sqlite3.Connection, snapshot: dict[str, Any], metric_code: str
) -> dict[str, Any]:
    """Lazy preparation using a snapshot the caller already loaded."""
    return _write_materials(conn, snapshot, only_metric=metric_code)


def ensure_all_versions(conn: sqlite3.Connection) -> dict[str, Any]:
    """Best-effort preparation of every published version (startup/retry)."""
    versions = [
        int(row["version"])
        for row in conn.execute("SELECT version FROM supply_versions ORDER BY version").fetchall()
    ]
    prepared: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for version in versions:
        try:
            prepared.append(materialize_version(conn, version))
        except Exception as exc:  # noqa: BLE001 - startup must keep serving
            errors.append({"version": version, "error": f"{type(exc).__name__}: {exc}"})
    return {
        "versions": versions,
        "prepared": prepared,
        "errors": errors,
        "ok": not errors,
    }


def prepare_request(
    conn: sqlite3.Connection, version: int | None, metric_code: str | None
) -> dict[str, Any]:
    """Dispatch for ``POST /api/v1/verify/materials/prepare`` and the CLI."""
    if metric_code is not None and version is None:
        raise service.CatalogError(
            422,
            "metric_code_requires_version",
            "指定 metric_code 时必须同时指定 version（单项资料按 版本+指标 存储）",
        )
    try:
        if version is not None and metric_code is not None:
            summary = prepare_metric(conn, version, metric_code)
            return {"ok": True, **summary}
        if version is not None:
            summary = materialize_version(conn, version)
            return {"ok": True, **summary}
        result = ensure_all_versions(conn)
        return {"ok": result["ok"], "mode": "all", **result}
    except service.CatalogError:
        raise
    except Exception as exc:  # noqa: BLE001 - map write failures to the API error format
        raise service.CatalogError(
            500,
            "material_prepare_failed",
            "复算资料准备或写入失败；校验接口仍会从原快照复算，可稍后重试",
            {"error": f"{type(exc).__name__}: {exc}"},
        ) from exc


# ---------------------------------------------------------------------------
# Read side: the fast single-metric recompute path
# ---------------------------------------------------------------------------

def try_prepared_verify(
    conn: sqlite3.Connection,
    *,
    version: int | None,
    metric_code: str,
    loop_values: dict[Any, Any],
) -> dict[str, Any] | None:
    """Return a ready material hit, or ``None`` when preparation is incomplete.

    Definitive ``404`` CatalogErrors are raised for a missing version or a
    metric absent from the version's frozen directory.  ``None`` means "not
    ready yet" and the caller must run the snapshot path and retry prep.
    """
    if version is None:
        version = service._latest_version_number(conn)
        if not version:
            return None

    # One narrow join settles both version existence and directory presence;
    # snapshot_json is never selected.  A missing supply_versions row means
    # the version does not exist; a NULL index row means materials are not
    # prepared yet (-> snapshot fallback + lazy retry).
    index_row = conn.execute(
        "SELECT vi.metric_codes_json AS metric_codes_json, vi.prepared_at AS prepared_at "
        "FROM supply_versions v LEFT JOIN verify_version_index vi ON vi.version = v.version "
        "WHERE v.version = ?",
        (version,),
    ).fetchone()
    if index_row is None:
        raise service.CatalogError(
            404, "version_not_found", f"供数清单版本 v{version} 不存在"
        )
    if index_row["metric_codes_json"] is None:
        # Version exists but its metric directory was never materialized.
        return None

    metric_codes = json.loads(index_row["metric_codes_json"])
    if metric_code not in metric_codes:
        # The frozen per-version directory settles existence without the
        # whole snapshot and without the live catalog.
        raise service.CatalogError(
            404, "metric_not_in_version", f"版本 v{version} 中没有指标 {metric_code}"
        )

    material_row = conn.execute(
        "SELECT metric_name, deadline_seconds, caliber_loops_json, formula_json, prepared_at "
        "FROM verify_metric_material WHERE version = ? AND metric_code = ?",
        (version, metric_code),
    ).fetchone()
    if material_row is None:
        # Directory knows the metric but this material row is not ready.
        return None

    caliber_loops = json.loads(material_row["caliber_loops_json"])
    formula = (
        json.loads(material_row["formula_json"])
        if material_row["formula_json"] is not None
        else None
    )

    used_codes = _used_field_codes(formula)
    loops_by_field: dict[str, list[str]] = {}
    if used_codes:
        placeholders = ",".join("?" for _ in used_codes)
        field_rows = conn.execute(
            f"SELECT field_code, loop_codes_json FROM verify_field_loop "
            f"WHERE version = ? AND field_code IN ({placeholders})",
            (version, *used_codes),
        ).fetchall()
        for row in field_rows:
            loops_by_field[row["field_code"]] = json.loads(row["loop_codes_json"])
        if any(code not in loops_by_field for code in used_codes):
            # Formula references a field whose normalized circuit list is
            # missing -> material incomplete; caller falls back + retries.
            return None

    check = service.build_verify_check(
        metric_code=metric_code,
        caliber_loops=caliber_loops,
        formula=formula,
        loop_values=loop_values,
        field_loop_lists=loops_by_field,
    )
    return {
        "version": version,
        "check": check,
        "material": {
            "source": "prepared",
            "version": version,
            "metric_code": metric_code,
            "field_loop_rows": len(loops_by_field),
            "prepared_at": material_row["prepared_at"],
        },
    }


# ---------------------------------------------------------------------------
# Inspection / CLI
# ---------------------------------------------------------------------------

def material_status(conn: sqlite3.Connection, version: int | None = None) -> dict[str, Any]:
    """Lightweight readiness report over the material tables only."""
    if version is not None:
        if conn.execute("SELECT 1 FROM supply_versions WHERE version=?", (version,)).fetchone() is None:
            raise service.CatalogError(
                404, "version_not_found", f"供数清单版本 v{version} 不存在"
            )
        version_filter = "WHERE v.version = ?"
        params: tuple[Any, ...] = (version,)
    else:
        version_filter = ""
        params = ()

    rows = conn.execute(
        f"SELECT v.version AS version, vi.metric_codes_json AS metric_codes_json, "
        f"vi.material_state AS material_state, vi.prepared_at AS index_prepared_at, "
        f"vi.updated_at AS index_updated_at "
        f"FROM supply_versions v LEFT JOIN verify_version_index vi ON vi.version = v.version "
        f"{version_filter} ORDER BY v.version",
        params,
    ).fetchall()

    versions: list[dict[str, Any]] = []
    for row in rows:
        ver = int(row["version"])
        codes = json.loads(row["metric_codes_json"]) if row["metric_codes_json"] else []
        metric_rows = {
            r["metric_code"]: r
            for r in conn.execute(
                "SELECT metric_code, formula_json, prepared_at FROM verify_metric_material WHERE version=?",
                (ver,),
            ).fetchall()
        }
        field_count = conn.execute(
            "SELECT COUNT(*) AS n FROM verify_field_loop WHERE version=?", (ver,)
        ).fetchone()["n"]
        versions.append(
            {
                "version": ver,
                "index_state": row["material_state"],
                "metric_count": len(codes),
                "metric_materials_ready": sum(1 for code in codes if code in metric_rows),
                "field_loop_rows": int(field_count),
                "index_prepared_at": row["index_prepared_at"],
                "metrics": [
                    {
                        "metric_code": code,
                        "material_ready": code in metric_rows,
                        "has_formula": (
                            bool(metric_rows[code]["formula_json"]) if code in metric_rows else False
                        ),
                        "prepared_at": metric_rows[code]["prepared_at"] if code in metric_rows else None,
                    }
                    for code in codes
                ],
            }
        )
    return {"timezone": "UTC", "material_schema_version": MATERIAL_SCHEMA_VERSION, "versions": versions}


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prepare persisted per-version/per-metric recompute materials for /verify/formula."
    )
    parser.add_argument("--version", type=int, default=None, help="仅准备指定供数版本；省略则准备全部版本")
    parser.add_argument("--metric-code", default=None, help="仅准备该版本下的单个指标（需与 --version 同用）")
    parser.add_argument("--all", action="store_true", help="准备全部已发布版本（默认行为，显式写法）")
    parser.add_argument("--db", default=None, help="SQLite 路径（默认取 ENERGY_DB 或项目 data/energy.db）")
    args = parser.parse_args(argv)

    if args.metric_code and args.version is None:
        parser.error("--metric-code requires --version")
    if args.all and args.version is not None:
        parser.error("--all cannot be combined with --version")
    if args.db:
        db.set_db_path(args.db)

    conn = db.init_db()
    try:
        result = prepare_request(conn, args.version, args.metric_code)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok", True) and not result.get("errors") else 1
    except service.CatalogError as exc:
        print(
            json.dumps(
                {"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}},
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(cli_main())

"""Application service: catalog registration, switch evaluation, versions.

The service is intentionally framework-free; ``app.main`` only wires HTTP.
All money/energy arithmetic relevant to formula equality stays in
:class:`fractions.Fraction` inside :mod:`app.solver`.
"""

from __future__ import annotations

import json
import logging
import random
import sqlite3
from datetime import date, datetime, timezone
from fractions import Fraction
from typing import Any, Sequence

from . import solver
from .timeutil import format_clock, iso_utc, next_day_instant, parse_clock

logger = logging.getLogger(__name__)

SELECTION_POLICY = "minimax_max_field_arrival_then_field_code"
TIMEZONE = "UTC"


class CatalogError(Exception):
    """An HTTP-mappable catalog/switch validation error."""

    def __init__(self, status_code: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Catalog reads
# ---------------------------------------------------------------------------

def get_loop_order(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT code FROM loops ORDER BY sort_order, rowid").fetchall()
    return [row["code"] for row in rows]


def _loop_codes(conn: sqlite3.Connection, table: str, code_column: str, code: str) -> list[str]:
    rows = conn.execute(
        f"SELECT loop_code FROM {table} WHERE {code_column} = ? ORDER BY position, rowid",
        (code,),
    ).fetchall()
    return [row["loop_code"] for row in rows]


def list_loops(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute("SELECT code, name, sort_order, created_at FROM loops ORDER BY sort_order, rowid")]


def list_fields(conn: sqlite3.Connection, active_only: bool = False) -> list[dict[str, Any]]:
    sql = (
        "SELECT code, name, arrival_seconds, status, created_at, stopped_at, stopped_request_id "
        "FROM fields"
    )
    if active_only:
        sql += " WHERE status = 'active'"
    sql += " ORDER BY code"
    fields: list[dict[str, Any]] = []
    for row in conn.execute(sql):
        item = dict(row)
        item["arrival_utc"] = format_clock(row["arrival_seconds"])
        item["loop_codes"] = _loop_codes(conn, "field_loops", "field_code", row["code"])
        fields.append(item)
    return fields


def list_metrics(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    metrics: list[dict[str, Any]] = []
    for row in conn.execute(
        "SELECT code, name, deadline_seconds, created_at FROM metrics ORDER BY code"
    ):
        item = dict(row)
        item["deadline_utc"] = format_clock(row["deadline_seconds"])
        item["loop_codes"] = _loop_codes(conn, "metric_loops", "metric_code", row["code"])
        metrics.append(item)
    return metrics


def catalog_overview(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "timezone": TIMEZONE,
        "loops": list_loops(conn),
        "fields": list_fields(conn),
        "metrics": list_metrics(conn),
        "counts": {
            "loops": conn.execute("SELECT COUNT(*) AS n FROM loops").fetchone()["n"],
            "fields": conn.execute("SELECT COUNT(*) AS n FROM fields").fetchone()["n"],
            "active_fields": conn.execute("SELECT COUNT(*) AS n FROM fields WHERE status='active'").fetchone()["n"],
            "stopped_fields": conn.execute("SELECT COUNT(*) AS n FROM fields WHERE status='stopped'").fetchone()["n"],
            "metrics": conn.execute("SELECT COUNT(*) AS n FROM metrics").fetchone()["n"],
        },
    }


# ---------------------------------------------------------------------------
# Catalog registration
# ---------------------------------------------------------------------------

def register_loop(conn: sqlite3.Connection, code: str, name: str | None) -> dict[str, Any]:
    if conn.execute("SELECT 1 FROM loops WHERE code = ?", (code,)).fetchone():
        raise CatalogError(409, "loop_exists", f"回路编号 {code!r} 已登记")
    order = conn.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM loops").fetchone()["n"]
    conn.execute("INSERT INTO loops (code, name, sort_order) VALUES (?, ?, ?)", (code, name or code, order))
    conn.commit()
    return {"code": code, "name": name or code, "sort_order": order}


def _require_loops(conn: sqlite3.Connection, loop_codes: list[str]) -> None:
    if not loop_codes:
        raise CatalogError(422, "empty_loop_set", "至少需要包含一个回路")
    missing = [
        code
        for code in dict.fromkeys(loop_codes)
        if not conn.execute("SELECT 1 FROM loops WHERE code = ?", (code,)).fetchone()
    ]
    if missing:
        raise CatalogError(
            422,
            "unknown_loop_codes",
            "包含未登记的回路，请先登记回路",
            {"missing_loop_codes": missing},
        )


def register_field(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    arrival_utc: str,
    loop_codes: list[str],
) -> dict[str, Any]:
    if conn.execute("SELECT 1 FROM fields WHERE code = ?", (code,)).fetchone():
        raise CatalogError(409, "field_exists", f"字段编号 {code!r} 已登记")
    arrival_seconds = parse_clock(arrival_utc)
    _require_loops(conn, loop_codes)
    unique_loops = list(dict.fromkeys(loop_codes))
    conn.execute(
        "INSERT INTO fields (code, name, arrival_seconds, status) VALUES (?, ?, ?, 'active')",
        (code, name, arrival_seconds),
    )
    conn.executemany(
        "INSERT INTO field_loops (field_code, loop_code, position) VALUES (?, ?, ?)",
        [(code, loop, pos) for pos, loop in enumerate(unique_loops)],
    )
    conn.commit()
    return next(f for f in list_fields(conn) if f["code"] == code)


def register_metric(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    deadline_utc: str,
    loop_codes: list[str],
) -> dict[str, Any]:
    if conn.execute("SELECT 1 FROM metrics WHERE code = ?", (code,)).fetchone():
        raise CatalogError(409, "metric_exists", f"指标编号 {code!r} 已登记")
    deadline_seconds = parse_clock(deadline_utc)
    _require_loops(conn, loop_codes)
    unique_loops = list(dict.fromkeys(loop_codes))
    conn.execute(
        "INSERT INTO metrics (code, name, deadline_seconds) VALUES (?, ?, ?)",
        (code, name, deadline_seconds),
    )
    conn.executemany(
        "INSERT INTO metric_loops (metric_code, loop_code, position) VALUES (?, ?, ?)",
        [(code, loop, pos) for pos, loop in enumerate(unique_loops)],
    )
    conn.commit()
    return next(m for m in list_metrics(conn) if m["code"] == code)


# ---------------------------------------------------------------------------
# Formula serialization
# ---------------------------------------------------------------------------

def serialize_formula(
    formula: solver.Formula,
    arrival_by_code: dict[str, int] | None = None,
    biz_date: date | None = None,
    deadline_seconds: int | None = None,
) -> dict[str, Any]:
    terms: list[dict[str, Any]] = []
    for term in formula.terms:
        coef = term.coefficient
        item: dict[str, Any] = {
            "field_code": term.field_code,
            "coefficient": solver.exact_coefficient_string(coef),
            "coefficient_num": coef.numerator,
            "coefficient_den": coef.denominator,
            "coefficient_decimal": float(coef),
        }
        if arrival_by_code and term.field_code in arrival_by_code:
            secs = arrival_by_code[term.field_code]
            item["arrival_utc"] = format_clock(secs)
            item["arrival_seconds"] = secs
        terms.append(item)

    earliest = formula.earliest_seconds
    result: dict[str, Any] = {
        "terms": terms,
        "term_count": len(terms),
        "earliest_start_utc": format_clock(earliest),
        "earliest_start_seconds": earliest,
    }
    if deadline_seconds is not None:
        result["deadline_utc"] = format_clock(deadline_seconds)
        result["on_time"] = earliest <= deadline_seconds
        result["slack_seconds"] = deadline_seconds - earliest
    if biz_date is not None:
        result["earliest_start_instant_utc"] = iso_utc(next_day_instant(biz_date, earliest))
        if deadline_seconds is not None:
            result["deadline_instant_utc"] = iso_utc(next_day_instant(biz_date, deadline_seconds))
    return result


# ---------------------------------------------------------------------------
# Switch evaluation (pure read-only verdict)
# ---------------------------------------------------------------------------

def validate_proposal(conn: sqlite3.Connection, field_ids: list[str]) -> list[str]:
    """Deduplicate and validate a submitted stop set. Returns unique codes."""
    proposed = list(dict.fromkeys(field_ids))
    if not proposed:
        raise CatalogError(422, "empty_proposal", "停收字段清单不能为空")
    all_fields = list_fields(conn)
    by_code = {f["code"]: f for f in all_fields}
    unknown = [code for code in proposed if code not in by_code]
    if unknown:
        raise CatalogError(
            400,
            "unknown_field_ids",
            "提交了未登记的字段编号",
            {"unknown_field_ids": unknown},
        )
    already_stopped = [code for code in proposed if by_code[code]["status"] == "stopped"]
    if already_stopped:
        raise CatalogError(
            409,
            "fields_already_stopped",
            "以下字段已在先前切换中停收，不参与后续核定；请勿重复提交",
            {"already_stopped_field_ids": already_stopped},
        )
    return proposed


def evaluate_proposal(
    conn: sqlite3.Connection,
    field_ids: list[str],
    biz_date: date | None = None,
) -> dict[str, Any]:
    """Evaluate a stop set against the currently active supply list.

    The candidate universe is every *active* field except the proposed ones;
    fields stopped by earlier switches are already status='stopped' and so
    never participate.  For each metric the exact minimax earliest formula is
    computed and checked against the metric's UTC cutoff.
    """
    proposed = validate_proposal(conn, field_ids)
    proposed_set = set(proposed)
    loop_codes_order = get_loop_order(conn)
    fields = list_fields(conn)
    active_fields = [f for f in fields if f["status"] == "active"]
    remaining = [f for f in active_fields if f["code"] not in proposed_set]

    candidates = [
        solver.FieldVector(
            code=f["code"],
            vector=solver.incidence_vector(loop_codes_order, f["loop_codes"]),
            arrival_seconds=f["arrival_seconds"],
        )
        for f in remaining
    ]
    arrival_by_code = {f["code"]: f["arrival_seconds"] for f in remaining}

    metric_results: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    feasible_count = 0

    for metric in list_metrics(conn):
        target = solver.incidence_vector(loop_codes_order, metric["loop_codes"])
        formula = solver.best_formula(target, candidates)
        deadline = metric["deadline_seconds"]
        detail: dict[str, Any] = {
            "code": metric["code"],
            "name": metric["name"],
            "loop_codes": metric["loop_codes"],
            "deadline_utc": metric["deadline_utc"],
            "deadline_seconds": deadline,
            "biz_date": biz_date.isoformat() if biz_date else None,
        }
        if formula is None:
            detail.update(
                status="blocked",
                blocked_reason="no_exact_formula",
                message="剩余在供字段的回路线性组合无法在有理数域上还原该指标原口径",
                formula=None,
                earliest_start_utc=None,
                earliest_start_seconds=None,
                on_time=False,
            )
            blocked.append(detail)
        else:
            formula_json = serialize_formula(
                formula, arrival_by_code=arrival_by_code, biz_date=biz_date, deadline_seconds=deadline
            )
            on_time = formula.earliest_seconds <= deadline
            detail.update(
                status="ok" if on_time else "blocked",
                blocked_reason=None if on_time else "deadline_exceeded",
                message=(
                    "可按替代公式按时算出"
                    if on_time
                    else f"最早开算 {format_clock(formula.earliest_seconds)} 晚于截止 {metric['deadline_utc']}"
                ),
                formula=formula_json,
                earliest_start_utc=format_clock(formula.earliest_seconds),
                earliest_start_seconds=formula.earliest_seconds,
                on_time=on_time,
            )
            if on_time:
                feasible_count += 1
            else:
                blocked.append(detail)
        metric_results.append(detail)

    effective = not blocked
    return {
        "selection_policy": SELECTION_POLICY,
        "timezone": TIMEZONE,
        "proposed_field_ids": proposed,
        "biz_date": biz_date.isoformat() if biz_date else None,
        "effective": effective,
        "all_metrics_on_time": effective,
        "counts": {
            "metrics_total": len(metric_results),
            "metrics_on_time": feasible_count,
            "blocked_metrics": len(blocked),
            "fields_active_before": len(active_fields),
            "fields_remaining_after": len(remaining),
        },
        "blocked_metrics": blocked,
        "metrics": metric_results,
    }


# ---------------------------------------------------------------------------
# Versioned supply snapshots
# ---------------------------------------------------------------------------

def build_snapshot(
    conn: sqlite3.Connection,
    version: int,
    note: str,
    switch_request_id: int | None,
    biz_date: date | None = None,
) -> dict[str, Any]:
    """Build the immutable same-version supply list + formulas snapshot."""
    loop_codes_order = get_loop_order(conn)
    fields = list_fields(conn, active_only=True)
    candidates = [
        solver.FieldVector(
            code=f["code"],
            vector=solver.incidence_vector(loop_codes_order, f["loop_codes"]),
            arrival_seconds=f["arrival_seconds"],
        )
        for f in fields
    ]
    arrival_by_code = {f["code"]: f["arrival_seconds"] for f in fields}

    metric_snapshots: list[dict[str, Any]] = []
    all_on_time = True
    for metric in list_metrics(conn):
        target = solver.incidence_vector(loop_codes_order, metric["loop_codes"])
        formula = solver.best_formula(target, candidates)
        if formula is None:
            all_on_time = False
            formula_json = None
            on_time = False
        else:
            formula_json = serialize_formula(
                formula, arrival_by_code=arrival_by_code, biz_date=biz_date,
                deadline_seconds=metric["deadline_seconds"],
            )
            on_time = formula.earliest_seconds <= metric["deadline_seconds"]
            all_on_time = all_on_time and on_time
        metric_snapshots.append(
            {
                "code": metric["code"],
                "name": metric["name"],
                "loop_codes": metric["loop_codes"],
                "deadline_utc": metric["deadline_utc"],
                "deadline_seconds": metric["deadline_seconds"],
                "on_time": on_time,
                "formula": formula_json,
            }
        )

    return {
        "version": version,
        "created_at": now_iso(),
        "switch_request_id": switch_request_id,
        "note": note,
        "selection_policy": SELECTION_POLICY,
        "timezone": TIMEZONE,
        "biz_date": biz_date.isoformat() if biz_date else None,
        "all_metrics_on_time": all_on_time,
        "fields": [
            {
                "code": f["code"],
                "name": f["name"],
                "arrival_utc": f["arrival_utc"],
                "arrival_seconds": f["arrival_seconds"],
                "loop_codes": f["loop_codes"],
            }
            for f in fields
        ],
        "metrics": metric_snapshots,
    }


def _latest_version_number(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM supply_versions").fetchone()
    return int(row["v"])


def ensure_baseline_version(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Create version 1 from the registered catalog if no version exists."""
    if _latest_version_number(conn) > 0:
        return get_version_snapshot(conn, _latest_version_number(conn))
    if conn.execute("SELECT COUNT(*) AS n FROM fields").fetchone()["n"] == 0:
        return None
    version = 1
    snapshot = build_snapshot(
        conn,
        version=version,
        note="初始供数清单：全部已登记字段在供，公式按最早可开算策略生成",
        switch_request_id=None,
    )
    conn.execute(
        "INSERT INTO supply_versions (version, created_at, switch_request_id, note, selection_policy, snapshot_json) "
        "VALUES (?, ?, NULL, ?, ?, ?)",
        (version, snapshot["created_at"], snapshot["note"], SELECTION_POLICY, json.dumps(snapshot, ensure_ascii=False)),
    )
    conn.commit()
    # Derived single-item recompute materials are prepared right away so the
    # version+metric verify fast path is warm after first boot.  Failure here
    # never blocks publishing the snapshot; verify falls back and retries.
    safe_materialize_version(conn, version)
    return snapshot


def safe_materialize_version(conn: sqlite3.Connection, version: int) -> dict[str, Any] | None:
    """Best-effort preparation of one version's verify materials."""
    try:
        from . import materials

        return materials.materialize_version(conn, version)
    except Exception as exc:  # noqa: BLE001
        logger.warning("verify material preparation failed for v%s: %r", version, exc)
        return None


def list_versions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT version, created_at, switch_request_id, note, snapshot_json FROM supply_versions ORDER BY version"
    ).fetchall()
    out = []
    for row in rows:
        snap = json.loads(row["snapshot_json"])
        out.append(
            {
                "version": row["version"],
                "created_at": row["created_at"],
                "switch_request_id": row["switch_request_id"],
                "note": row["note"],
                "field_count": len(snap.get("fields", [])),
                "metric_count": len(snap.get("metrics", [])),
                "all_metrics_on_time": snap.get("all_metrics_on_time"),
            }
        )
    return out


def get_version_snapshot(conn: sqlite3.Connection, version: int, biz_date: date | None = None) -> dict[str, Any]:
    row = conn.execute("SELECT snapshot_json FROM supply_versions WHERE version = ?", (version,)).fetchone()
    if row is None:
        raise CatalogError(404, "version_not_found", f"供数清单版本 v{version} 不存在")
    snapshot = json.loads(row["snapshot_json"])
    if biz_date is not None:
        snapshot["biz_date"] = biz_date.isoformat()
        for metric in snapshot["metrics"]:
            formula = metric.get("formula")
            if formula is None:
                continue
            earliest = formula["earliest_start_seconds"]
            deadline = metric["deadline_seconds"]
            formula["earliest_start_instant_utc"] = iso_utc(next_day_instant(biz_date, earliest))
            formula["deadline_instant_utc"] = iso_utc(next_day_instant(biz_date, deadline))
    return snapshot


def latest_snapshot(conn: sqlite3.Connection, biz_date: date | None = None) -> dict[str, Any]:
    version = _latest_version_number(conn)
    if version == 0:
        ensured = ensure_baseline_version(conn)
        if ensured is None:
            raise CatalogError(409, "catalog_empty", "尚未登记任何字段，无法生成供数清单")
        version = 1
    return get_version_snapshot(conn, version, biz_date=biz_date)


# ---------------------------------------------------------------------------
# Switch submission (atomic apply / blocked audit)
# ---------------------------------------------------------------------------

def submit_switch(
    conn: sqlite3.Connection,
    field_ids: list[str],
    note: str | None = None,
    biz_date: date | None = None,
) -> dict[str, Any]:
    """Evaluate and, only if every metric stays on time, apply atomically."""
    proposed = validate_proposal(conn, field_ids)
    before_version = _latest_version_number(conn)
    evaluation = evaluate_proposal(conn, proposed, biz_date=biz_date)
    submitted_at = now_iso()

    try:
        cur = conn.execute(
            "INSERT INTO switch_requests (submitted_at, field_codes_json, note, status, "
            "catalog_version_before, result_json) VALUES (?, ?, ?, 'blocked', ?, ?)",
            (
                submitted_at,
                json.dumps(proposed, ensure_ascii=False),
                note,
                before_version or None,
                json.dumps(evaluation, ensure_ascii=False),
            ),
        )
        request_id = int(cur.lastrowid)

        if not evaluation["effective"]:
            # Verdict blocked: original list and formulas remain untouched.
            conn.execute(
                "UPDATE switch_requests SET status = 'blocked', result_json = ? WHERE id = ?",
                (json.dumps(evaluation, ensure_ascii=False), request_id),
            )
            conn.commit()
            return {"applied": False, "request_id": request_id, "evaluation": evaluation}

        # All settlements remain computable on time -> apply the stop set.
        for code in proposed:
            conn.execute(
                "UPDATE fields SET status = 'stopped', stopped_at = ?, stopped_request_id = ? WHERE code = ?",
                (submitted_at, request_id, code),
            )

        new_version = before_version + 1
        snapshot = build_snapshot(
            conn,
            version=new_version,
            note=note or f"停收 {', '.join(proposed)}",
            switch_request_id=request_id,
        )
        conn.execute(
            "INSERT INTO supply_versions (version, created_at, switch_request_id, note, selection_policy, snapshot_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                new_version,
                snapshot["created_at"],
                request_id,
                snapshot["note"],
                SELECTION_POLICY,
                json.dumps(snapshot, ensure_ascii=False),
            ),
        )
        evaluation["catalog_version_after"] = new_version
        conn.execute(
            "UPDATE switch_requests SET status = 'applied', catalog_version_after = ?, result_json = ? WHERE id = ?",
            (new_version, json.dumps(evaluation, ensure_ascii=False), request_id),
        )
        conn.commit()
        # New immutable version is published: prepare its single-item
        # recompute materials best-effort (snapshot remains the source of
        # truth and the verify endpoint retries preparation on demand).
        safe_materialize_version(conn, new_version)
        return {
            "applied": True,
            "request_id": request_id,
            "version": new_version,
            "snapshot": snapshot,
            "evaluation": evaluation,
        }
    except Exception:
        conn.rollback()
        raise


def list_switch_requests(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, submitted_at, field_codes_json, note, status, catalog_version_before, "
        "catalog_version_after FROM switch_requests ORDER BY id DESC"
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["field_ids"] = json.loads(item.pop("field_codes_json"))
        out.append(item)
    return out


def get_switch_request(conn: sqlite3.Connection, request_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM switch_requests WHERE id = ?", (request_id,)).fetchone()
    if row is None:
        raise CatalogError(404, "request_not_found", f"切换申请 #{request_id} 不存在")
    item = dict(row)
    item["field_ids"] = json.loads(item.pop("field_codes_json"))
    item["result"] = json.loads(item.pop("result_json"))
    return item


# ---------------------------------------------------------------------------
# Exact numeric verification against arbitrary loop net values
# ---------------------------------------------------------------------------

def _fraction_value(raw: Any) -> Fraction:
    if isinstance(raw, Fraction):
        return raw
    if isinstance(raw, bool):
        return Fraction(int(raw))
    if isinstance(raw, int):
        return Fraction(raw)
    if isinstance(raw, float):
        # str(float) gives the shortest decimal that round-trips; exact as written.
        return Fraction(str(raw))
    return Fraction(str(raw).strip())


def _field_values_from_loops(
    conn: sqlite3.Connection, loop_values: dict[str, Fraction], field_codes: list[str] | None = None
) -> dict[str, Fraction]:
    """Compute each field's day value as the sum of its contained loops."""
    sql = "SELECT field_code, loop_code FROM field_loops"
    params: tuple[Any, ...] = ()
    if field_codes is not None:
        if not field_codes:
            return {}
        placeholders = ",".join("?" for _ in field_codes)
        sql += f" WHERE field_code IN ({placeholders})"
        params = tuple(field_codes)
    values: dict[str, Fraction] = {}
    for row in conn.execute(sql, params):
        values.setdefault(row["field_code"], Fraction(0))
        values[row["field_code"]] += loop_values.get(row["loop_code"], Fraction(0))
    return values


def _echo_loop_values(loop_values: dict[str, Fraction]) -> dict[str, str]:
    return {code: solver.exact_coefficient_string(value) for code, value in loop_values.items()}


def build_verify_check(
    *,
    metric_code: str,
    caliber_loops: Sequence[str],
    formula: dict[str, Any] | None,
    loop_values: dict[str, Fraction],
    field_loop_lists: dict[str, list[str]] | None = None,
    conn: sqlite3.Connection | None = None,
    used_field_codes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compute one metric's exact verification item.

    This is the single arithmetic core shared by the full-snapshot recompute
    and the prepared-material fast path, so the returned ``caliber_value``,
    ``formula_value`` and every ``term_values`` contribution are guaranteed
    to be identical between the two routes.

    Field day values are either summed from an explicit frozen
    ``field_loop_lists`` mapping (prepared material) or read from the live
    ``field_loops`` catalog table for ``used_field_codes`` (snapshot
    fallback).  Any loop absent from the request counts as zero, matching the
    original rule.
    """
    caliber = sum((loop_values.get(code, Fraction(0)) for code in caliber_loops), Fraction(0))
    if formula is None:
        # No published exact formula for this version's metric: keep the
        # original no_formula rule (the caliber value is still returned).
        return {
            "metric_code": metric_code,
            "equal": False,
            "reason": "no_formula",
            "caliber_value": solver.exact_coefficient_string(caliber),
            "formula_value": None,
        }

    terms = formula["terms"]
    if field_loop_lists is not None:
        field_values: dict[str, Fraction] = {
            code: sum((loop_values.get(loop_code, Fraction(0)) for loop_code in loops), Fraction(0))
            for code, loops in field_loop_lists.items()
        }
    else:
        if conn is None:
            raise ValueError("conn is required when field_loop_lists is not supplied")
        field_values = _field_values_from_loops(conn, loop_values, list(used_field_codes or []))

    formula_value = Fraction(0)
    term_values: list[dict[str, Any]] = []
    for term in terms:
        coef = Fraction(term["coefficient_num"], term["coefficient_den"])
        fv = field_values.get(term["field_code"], Fraction(0))
        contribution = coef * fv
        formula_value += contribution
        term_values.append(
            {
                "field_code": term["field_code"],
                "coefficient": term["coefficient"],
                "field_value": solver.exact_coefficient_string(fv),
                "contribution": solver.exact_coefficient_string(contribution),
            }
        )
    return {
        "metric_code": metric_code,
        "equal": formula_value == caliber,
        "caliber_value": solver.exact_coefficient_string(caliber),
        "formula_value": solver.exact_coefficient_string(formula_value),
        "term_values": term_values,
    }


def verify_formula(
    conn: sqlite3.Connection,
    loop_values_raw: dict[str, Any],
    version: int | None = None,
    metric_code: str | None = None,
) -> dict[str, Any]:
    """Verify loop net values against one version's metric formula(s).

    When both ``version`` (or the latest version) and ``metric_code`` are
    given and the per-version prepared recompute material is complete, only
    the tiny material rows for that one metric plus its formula-used field
    circuit lists are read -- the whole ``snapshot_json`` and the live
    catalog are not touched.  Otherwise the original full-snapshot path runs
    and the selected metric's material is (best-effort) (re)built so later
    requests take the fast path.  A missing/unfinished material is never
    mistaken for a missing metric: metric absence is decided from the
    version's frozen metric directory or from the snapshot itself.
    """
    loop_values = {code: _fraction_value(value) for code, value in loop_values_raw.items()}
    echo = _echo_loop_values(loop_values)

    # Fast path: persisted per-(version, metric) recompute material.
    if metric_code is not None:
        from . import materials

        try:
            hit = materials.try_prepared_verify(
                conn, version=version, metric_code=metric_code, loop_values=loop_values
            )
        except CatalogError:
            # Genuine version/metric-not-found from the frozen index.
            raise
        except Exception as exc:  # noqa: BLE001 - any material-store issue must fall back
            logger.warning("prepared verify material lookup failed, falling back to snapshot: %r", exc)
            hit = None

        if hit is not None:
            check = hit["check"]
            return {
                "version": hit["version"],
                "all_equal": bool(check["equal"]),
                "loop_values": echo,
                "checks": [check],
                "material": hit["material"],
            }

    # Original path: load the immutable version snapshot (whole JSON) and
    # recompute every requested metric from it.
    snapshot = (
        get_version_snapshot(conn, version)
        if version is not None
        else latest_snapshot(conn)
    )

    checks: list[dict[str, Any]] = []
    for metric in snapshot["metrics"]:
        if metric_code is not None and metric["code"] != metric_code:
            continue
        used_fields = [term["field_code"] for term in (metric.get("formula") or {}).get("terms", [])]
        checks.append(
            build_verify_check(
                metric_code=metric["code"],
                caliber_loops=metric["loop_codes"],
                formula=metric.get("formula"),
                loop_values=loop_values,
                conn=conn,
                used_field_codes=used_fields,
            )
        )
    if metric_code is not None and not checks:
        raise CatalogError(404, "metric_not_in_version", f"版本 v{snapshot['version']} 中没有指标 {metric_code}")

    result: dict[str, Any] = {
        "version": snapshot["version"],
        "all_equal": all(check["equal"] for check in checks),
        "loop_values": echo,
        "checks": checks,
    }

    if metric_code is not None:
        # Best-effort (re)preparation from the snapshot just recomputed from.
        # Failures are reported in the provenance block but never fail the
        # verification; the next request retries preparation.
        material_meta: dict[str, Any] = {
            "source": "snapshot_fallback",
            "version": snapshot["version"],
            "metric_code": metric_code,
            "prepared": False,
        }
        try:
            from . import materials

            prep = materials.prepare_metric_from_snapshot(
                conn, snapshot=snapshot, metric_code=metric_code
            )
            material_meta.update(
                {
                    "prepared": True,
                    "field_loop_rows": prep.get("field_loop_rows"),
                    "prepared_at": prep.get("prepared_at"),
                    "retried": True,
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("lazy material preparation failed for v%s/%s: %r", snapshot["version"], metric_code, exc)
            material_meta["error"] = f"{type(exc).__name__}: {exc}"
        result["material"] = material_meta

    return result


def random_check(
    conn: sqlite3.Connection,
    iterations: int = 200,
    seed: int = 20261204,
    spread: int = 50,
    version: int | None = None,
) -> dict[str, Any]:
    """Throw random (possibly negative) integer loop values at every formula.

    This is the empirical companion to the exact vector-space proof: for each
    generated day's net loop values, every published formula is evaluated and
    compared with the metric's direct loop sum using exact rational arithmetic.
    """
    iterations = max(1, min(int(iterations), 10000))
    rng = random.Random(seed)
    snapshot = get_version_snapshot(conn, version) if version is not None else latest_snapshot(conn)
    loop_codes = get_loop_order(conn)

    failures: list[dict[str, Any]] = []
    total_checks = 0
    for iteration in range(iterations):
        values = {code: Fraction(rng.randint(-spread, spread)) for code in loop_codes}
        field_values = _field_values_from_loops(conn, values)
        for metric in snapshot["metrics"]:
            formula = metric.get("formula")
            if formula is None:
                continue
            total_checks += 1
            caliber = sum((values.get(code, Fraction(0)) for code in metric["loop_codes"]), Fraction(0))
            result = Fraction(0)
            for term in formula["terms"]:
                coef = Fraction(term["coefficient_num"], term["coefficient_den"])
                result += coef * field_values.get(term["field_code"], Fraction(0))
            if result != caliber:
                failures.append(
                    {
                        "iteration": iteration,
                        "metric_code": metric["code"],
                        "loop_values": {k: str(v) for k, v in values.items()},
                        "caliber": str(caliber),
                        "formula": str(result),
                    }
                )
                if len(failures) >= 10:
                    break
        if failures:
            break

    return {
        "version": snapshot["version"],
        "iterations": iterations,
        "seed": seed,
        "loop_count": len(loop_codes),
        "metric_checks_per_iteration": len([m for m in snapshot["metrics"] if m.get("formula")]),
        "total_equal_checks": total_checks,
        "all_equal": not failures,
        "failures": failures,
    }

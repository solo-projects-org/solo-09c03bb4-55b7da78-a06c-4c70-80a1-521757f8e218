"""FastAPI application for the energy-warehouse field-switching service.

Run locally:
    python -m app.seed --reset        # load the demo catalog
    uvicorn app.main:app --reload

In Docker Compose the container runs ``python -m app.seed`` then uvicorn.
Interactive docs: /docs  (OpenAPI at /openapi.json).
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import date

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from . import db, materials, service
from .schemas import (
    FieldIn,
    LoopIn,
    MetricIn,
    RandomCheckIn,
    SwitchPreviewIn,
    SwitchRequestIn,
    VerifyFormulaIn,
    VerifyMaterialPrepareIn,
)
from .timeutil import today_utc

APP_TITLE = "能耗仓电表字段停收切换 API"
APP_VERSION = "1.1.0"


def _demo_admin_enabled() -> bool:
    return os.environ.get("ENABLE_DEMO_ADMIN", "0").strip().lower() in {"1", "true", "yes", "on"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    _bootstrap = db.init_db()
    _bootstrap.close()
    # First boot with an empty database: load the demo catalog unless disabled.
    if os.environ.get("AUTO_SEED", "1").strip().lower() not in {"0", "false", "no", "off"}:
        conn = db.connect()
        try:
            if conn.execute("SELECT COUNT(*) AS n FROM fields").fetchone()["n"] == 0:
                from .seed import seed_demo

                seed_demo(conn)
            service.ensure_baseline_version(conn)
            # Warm the persisted per-version/per-metric recompute materials so
            # version+metric verify requests take the narrow fast path even
            # after a restart.  Best-effort: failures stay on the snapshot
            # fallback and are retried lazily / via the prepare endpoint.
            materials.ensure_all_versions(conn)
        finally:
            conn.close()
    yield


app = FastAPI(
    title=APP_TITLE,
    version=APP_VERSION,
    description=(
        "登记回路/字段/日结指标的包含关系与 UTC 时刻；提交停收字段组后，"
        "仅当所有日结都能用精确系数的替代公式在截止前算出才生效，否则返回受阻指标。"
        "下游按版本查询同一版供数清单与各指标的最早可开算替代公式。"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(service.CatalogError)
async def catalog_error_handler(request: Request, exc: service.CatalogError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "applied": False,
            "error": {"code": exc.code, "message": exc.message, "details": exc.details},
        },
    )


def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Meta / health
# ---------------------------------------------------------------------------

@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": APP_TITLE,
        "version": APP_VERSION,
        "docs": "/docs",
        "openapi": "/openapi.json",
        "endpoints": [
            "GET  /api/v1/health",
            "GET  /api/v1/catalog",
            "POST /api/v1/loops",
            "POST /api/v1/fields",
            "POST /api/v1/metrics",
            "POST /api/v1/switch-previews",
            "POST /api/v1/switch-requests",
            "GET  /api/v1/switch-requests",
            "GET  /api/v1/supply-list",
            "GET  /api/v1/supply-list/versions",
            "GET  /api/v1/supply-list/versions/{version}",
            "POST /api/v1/verify/formula",
            "POST /api/v1/verify/random-check",
            "GET  /api/v1/verify/materials",
            "POST /api/v1/verify/materials/prepare",
            "POST /api/v1/admin/reset-demo",
        ],
    }


@app.get("/api/v1/health", tags=["meta"])
def health(conn=Depends(get_conn)) -> dict:
    latest = service._latest_version_number(conn)
    return {
        "status": "ok",
        "service_version": APP_VERSION,
        "timezone": "UTC",
        "database": str(db.get_db_path()),
        "catalog_version": latest,
        "demo_admin": _demo_admin_enabled(),
        "counts": service.catalog_overview(conn)["counts"],
    }


# ---------------------------------------------------------------------------
# Catalog registration
# ---------------------------------------------------------------------------

@app.get("/api/v1/catalog", tags=["catalog"])
def get_catalog(conn=Depends(get_conn)) -> dict:
    return service.catalog_overview(conn)


@app.post("/api/v1/loops", status_code=201, tags=["catalog"])
def create_loop(payload: LoopIn, conn=Depends(get_conn)) -> dict:
    return service.register_loop(conn, payload.code, payload.name)


@app.post("/api/v1/fields", status_code=201, tags=["catalog"])
def create_field(payload: FieldIn, conn=Depends(get_conn)) -> dict:
    return service.register_field(conn, payload.code, payload.name, payload.arrival_utc, payload.loop_codes)


@app.post("/api/v1/metrics", status_code=201, tags=["catalog"])
def create_metric(payload: MetricIn, conn=Depends(get_conn)) -> dict:
    return service.register_metric(conn, payload.code, payload.name, payload.deadline_utc, payload.loop_codes)


# ---------------------------------------------------------------------------
# Switch trial / submission
# ---------------------------------------------------------------------------

@app.post("/api/v1/switch-previews", tags=["switch"])
def preview_switch(payload: SwitchPreviewIn, conn=Depends(get_conn)) -> dict:
    """Trial-run a stop set: full verdict without persisting anything."""
    return service.evaluate_proposal(conn, payload.field_ids, biz_date=payload.biz_date)


@app.post("/api/v1/switch-requests", tags=["switch"])
def submit_switch(payload: SwitchRequestIn, conn=Depends(get_conn)) -> JSONResponse:
    """Submit a stop group. Applies atomically iff every metric stays on time.

    * 201 ``applied=true``  -> fields marked stopped, new supply version published.
    * 409 ``applied=false`` -> blocked metrics listed; catalog and formulas unchanged.
    """
    result = service.submit_switch(conn, payload.field_ids, note=payload.note, biz_date=payload.biz_date)
    if result["applied"]:
        return JSONResponse(status_code=201, content=result)
    return JSONResponse(status_code=409, content=result)


@app.get("/api/v1/switch-requests", tags=["switch"])
def list_switch_requests(conn=Depends(get_conn)) -> dict:
    return {"requests": service.list_switch_requests(conn)}


@app.get("/api/v1/switch-requests/{request_id}", tags=["switch"])
def get_switch_request(request_id: int, conn=Depends(get_conn)) -> dict:
    return service.get_switch_request(conn, request_id)


# ---------------------------------------------------------------------------
# Versioned supply list + alternative formulas
# ---------------------------------------------------------------------------

@app.get("/api/v1/supply-list", tags=["supply"])
def get_supply_list(
    version: int | None = Query(default=None, ge=1),
    biz_date: date | None = Query(default=None, description="业务日期(UTC)，用于渲染绝对开算/截止时刻；默认当天 UTC"),
    conn=Depends(get_conn),
) -> dict:
    effective_date = biz_date or today_utc()
    if version is not None:
        return service.get_version_snapshot(conn, version, biz_date=effective_date)
    return service.latest_snapshot(conn, biz_date=effective_date)


@app.get("/api/v1/supply-list/versions", tags=["supply"])
def list_supply_versions(conn=Depends(get_conn)) -> dict:
    return {"policy": service.SELECTION_POLICY, "timezone": "UTC", "versions": service.list_versions(conn)}


@app.get("/api/v1/supply-list/versions/{version}", tags=["supply"])
def get_supply_version(
    version: int,
    biz_date: date | None = Query(default=None),
    conn=Depends(get_conn),
) -> dict:
    return service.get_version_snapshot(conn, version, biz_date=biz_date or today_utc())


# ---------------------------------------------------------------------------
# Exact-equality verification
# ---------------------------------------------------------------------------

@app.post("/api/v1/verify/formula", tags=["verify"])
def verify_formula(payload: VerifyFormulaIn, conn=Depends(get_conn)) -> dict:
    return service.verify_formula(
        conn,
        loop_values_raw=payload.loop_values,
        version=payload.version,
        metric_code=payload.metric_code,
    )


@app.post("/api/v1/verify/random-check", tags=["verify"])
def random_check(payload: RandomCheckIn, conn=Depends(get_conn)) -> dict:
    return service.random_check(
        conn,
        iterations=payload.iterations,
        seed=payload.seed,
        spread=payload.spread,
        version=payload.version,
    )


# ---------------------------------------------------------------------------
# Prepared single-metric recompute materials (historical version speed path)
# ---------------------------------------------------------------------------

@app.get("/api/v1/verify/materials", tags=["verify"])
def get_verify_materials(
    version: int | None = Query(default=None, ge=1, description="只看指定版本；省略则返回全部版本"),
    conn=Depends(get_conn),
) -> dict:
    """Readiness of the persisted per-version/per-metric recompute materials.

    Only the material tables are queried; this never loads snapshot_json.
    """
    return materials.material_status(conn, version=version)


@app.post("/api/v1/verify/materials/prepare", tags=["verify"])
def prepare_verify_materials(payload: VerifyMaterialPrepareIn, conn=Depends(get_conn)) -> dict:
    """(Re)build recompute materials.

    * ``{version, metric_code}`` -> one historical single-metric material.
    * ``{version}``             -> every metric + shared field circuits of one version.
    * ``{}``                     -> every published version (startup retry / offline warm-up).

    The verify endpoint also prepares lazily and retries on every request, so
    this endpoint is the explicit "备齐 / 重试" hook for finance operations.
    """
    return materials.prepare_request(conn, version=payload.version, metric_code=payload.metric_code)


# ---------------------------------------------------------------------------
# Demo-only admin helpers (disabled unless ENABLE_DEMO_ADMIN=1)
# ---------------------------------------------------------------------------

@app.post("/api/v1/admin/reset-demo", tags=["admin"])
def reset_demo(conn=Depends(get_conn)) -> dict:
    if not _demo_admin_enabled():
        raise service.CatalogError(
            403,
            "admin_disabled",
            "演示重置接口未开启；请用 `python -m app.seed --reset` 或在 Compose 中设置 ENABLE_DEMO_ADMIN=1",
        )
    # The request-scoped connection stays open until the dependency tears
    # down; unlinking the SQLite file underneath it is safe on Linux and the
    # next connection opens the freshly initialized file.
    db.reset_database_file()
    new_conn = db.connect()
    try:
        from .seed import seed_demo

        counts = seed_demo(new_conn)
        overview = service.catalog_overview(new_conn)
    finally:
        new_conn.close()
    return {"reset": True, "seed_counts": counts, "catalog": overview}

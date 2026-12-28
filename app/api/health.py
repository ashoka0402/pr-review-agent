"""Liveness, readiness and low-cardinality operational metrics."""

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()


@router.get("/")
@router.get("/live")
async def health_check():
    return {"status": "alive"}


@router.get("/ready")
async def readiness_check(request: Request):
    checks = request.app.state.settings.readiness()
    try:
        checks["worker"] = await asyncio.to_thread(request.app.state.store.worker_ready)
        await asyncio.to_thread(request.app.state.store.status_counts)
        checks["database"] = True
    except Exception:
        checks["database"] = False
    ready = all(checks.values())
    return JSONResponse(
        {"status": "ready" if ready else "not_ready", "checks": checks}, status_code=200 if ready else 503
    )


@router.get("/metrics")
async def metrics(request: Request):
    if not request.app.state.settings.ENABLE_METRICS:
        return JSONResponse({"error": "disabled"}, status_code=404)
    return {
        "jobs": await asyncio.to_thread(request.app.state.store.status_counts),
        **await asyncio.to_thread(request.app.state.store.metrics),
    }

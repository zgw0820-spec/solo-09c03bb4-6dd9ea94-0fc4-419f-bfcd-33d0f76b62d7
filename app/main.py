"""Kubernetes Service 拓扑路由演练 —— FastAPI 入口。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .drill import DrillError
from .solver import MAX_ENDPOINTS, MAX_ZONES, ValidationError
from .store import store

app = FastAPI(title="Topology Routing Lab", version="1.1.0")

STATIC_DIR = Path(__file__).parent / "static"


class ConfigIn(BaseModel):
    zone_rates: Optional[Dict[str, float]] = None
    capacities: Optional[Dict[str, float]] = None  # 端点 id -> 承载上限


class ReadyIn(BaseModel):
    ready: bool


class SimulateIn(BaseModel):
    source_zone: str
    count: int = Field(gt=0, le=10000)


class DrillSwitchIn(BaseModel):
    source_zone: str
    use_latest: bool = True


@app.exception_handler(ValidationError)
async def validation_error_handler(_request, exc: ValidationError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(DrillError)
async def drill_error_handler(_request, exc: DrillError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail()})


@app.get("/api/state")
async def get_state():
    return store.snapshot()


@app.post("/api/import")
async def import_slice(payload: dict):
    # 直接接受原始 JSON 文本形式的 EndpointSlice 对象
    import json

    try:
        raw = json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"请求体不是合法 JSON: {exc}")
    return await store.load_slice(raw)


@app.post("/api/config")
async def update_config(cfg: ConfigIn):
    return await store.update_config(cfg.zone_rates, cfg.capacities)


@app.post("/api/endpoints/{endpoint_id}/ready")
async def set_ready(endpoint_id: str, body: ReadyIn):
    return await store.set_ready(endpoint_id, body.ready)


@app.post("/api/simulate")
async def simulate(body: SimulateIn):
    return await store.simulate(body.source_zone, body.count)


@app.post("/api/reset")
async def reset():
    await store.reset()
    return {"ok": True}


# ---------- 逐区换表演练 ----------


@app.post("/api/drill/start")
async def start_drill():
    try:
        return await store.start_drill()
    except DrillError as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail()})


@app.post("/api/drill/switch")
async def drill_switch(body: DrillSwitchIn):
    try:
        return await store.switch_table(body.source_zone, body.use_latest)
    except DrillError as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail()})


@app.post("/api/drill/simulate")
async def drill_simulate(body: SimulateIn):
    try:
        return await store.simulate_drill(body.source_zone, body.count)
    except DrillError as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail()})


@app.post("/api/drill/reset")
async def drill_reset():
    await store.reset()
    return {"ok": True}


@app.get("/api/limits")
async def limits():
    return {"max_zones": MAX_ZONES, "max_endpoints": MAX_ENDPOINTS}


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

"""Kubernetes Service 拓扑路由演练 —— FastAPI 入口。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .solver import MAX_ENDPOINTS, MAX_ZONES, ValidationError
from .store import store

app = FastAPI(title="Topology Routing Lab", version="1.0.0")

STATIC_DIR = Path(__file__).parent / "static"


class ConfigIn(BaseModel):
    zone_rates: Optional[Dict[str, float]] = None
    capacities: Optional[Dict[str, float]] = None  # 端点 id -> 承载上限


class ReadyIn(BaseModel):
    ready: bool


class SimulateIn(BaseModel):
    source_zone: str
    count: int = Field(gt=0, le=10000)


@app.exception_handler(ValidationError)
async def validation_error_handler(_request, exc: ValidationError):
    raise HTTPException(status_code=400, detail=str(exc))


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
    try:
        return await store.load_slice(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/config")
async def update_config(cfg: ConfigIn):
    try:
        return await store.update_config(cfg.zone_rates, cfg.capacities)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/endpoints/{endpoint_id}/ready")
async def set_ready(endpoint_id: str, body: ReadyIn):
    try:
        return await store.set_ready(endpoint_id, body.ready)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/simulate")
async def simulate(body: SimulateIn):
    try:
        return await store.simulate(body.source_zone, body.count)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/reset")
async def reset():
    await store.reset()
    return {"ok": True}


@app.get("/api/limits")
async def limits():
    return {"max_zones": MAX_ZONES, "max_endpoints": MAX_ENDPOINTS}


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

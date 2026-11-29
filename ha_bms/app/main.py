"""FastAPI Ingress web server and precision background scheduler for HEMS App."""
from __future__ import annotations

import asyncio
import datetime
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .config import AppConfig
from .orchestrator import HEMSOrchestrator

STATIC_DIR = Path(__file__).parent / "static"

config = AppConfig()
log_level_name = str(config.general.get("log_level", "info")).upper()
logging.basicConfig(
    level=getattr(logging, log_level_name, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("hems.main")

orchestrator = HEMSOrchestrator(config)
_next_run_at: datetime.datetime | None = None


def _seconds_until_next_tick(interval_seconds: int) -> float:
    now = datetime.datetime.now()
    if interval_seconds == 300:
        # Align cleanly to exact 5-minute clock ticks (:00, :05, :10, ...)
        secs_into_slot = (now.minute % 5) * 60 + now.second + now.microsecond / 1_000_000.0
        wait = 300.0 - secs_into_slot
        return wait if wait >= 1.0 else 300.0
    return float(max(30, interval_seconds))


async def _scheduler_loop() -> None:
    global _next_run_at
    while True:
        try:
            await asyncio.to_thread(orchestrator.run_once)
        except Exception as exc:
            logger.exception("Orchestrator run failed: %s", exc)
        interval = int(config.general.get("run_interval_seconds", 300))
        wait_s = _seconds_until_next_tick(interval)
        _next_run_at = datetime.datetime.now() + datetime.timedelta(seconds=wait_s)
        await asyncio.sleep(wait_s)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_scheduler_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Home Energy Manager (HEMS)", version=__version__, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class DeparturePayload(BaseModel):
    label: str = Field(default="", max_length=80)
    departure_time: str
    distance_km: float = Field(ge=0, le=2000)
    duration_hours: float = Field(default=0.0, ge=0, le=720)
    recurrence: str = Field(default="None")
    active: bool = Field(default=True)


class DeparturePatch(BaseModel):
    label: str | None = Field(default=None, max_length=80)
    departure_time: str | None = None
    distance_km: float | None = Field(default=None, ge=0, le=2000)
    duration_hours: float | None = Field(default=None, ge=0, le=720)
    recurrence: str | None = None
    active: bool | None = None


class OverridesPayload(BaseModel):
    dry_run: bool | None = None
    battery_enabled: bool | None = None
    ev_enabled: bool | None = None
    saldering_active: bool | None = None
    phase_mode: str | None = None
    single_phase: str | None = None


def _attach_meta(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    out["next_run_at"] = _next_run_at.isoformat(timespec="seconds") if _next_run_at else None
    return out


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "connection_mode": orchestrator.ha.connection_mode,
        "dry_run": config.dry_run,
        "has_snapshot": orchestrator.last_output is not None,
    }


@app.get("/api/status")
async def get_status() -> dict[str, Any]:
    if orchestrator.last_output is None:
        result = await asyncio.to_thread(orchestrator.run_once)
        return _attach_meta(result)
    return _attach_meta(orchestrator.last_output)


@app.post("/api/run")
async def trigger_run() -> dict[str, Any]:
    result = await asyncio.to_thread(orchestrator.run_once)
    return _attach_meta(result)


@app.get("/api/config")
async def get_config() -> dict[str, Any]:
    return config.sanitized_summary()


@app.post("/api/overrides")
async def update_overrides(payload: OverridesPayload) -> dict[str, Any]:
    updates = payload.model_dump(exclude_unset=True)
    if "phase_mode" in updates and updates["phase_mode"] not in (None, "Auto", "1-Phase", "3-Phase"):
        raise HTTPException(status_code=400, detail="Invalid phase_mode")
    if "single_phase" in updates and updates["single_phase"] not in (None, "L1", "L2", "L3"):
        raise HTTPException(status_code=400, detail="Invalid single_phase")

    config.save_overrides(updates)

    # Mirror phase selections to HA helper entities if configured and not dry-run
    if not config.dry_run and not orchestrator.ha.demo_mode:
        if "phase_mode" in updates and updates["phase_mode"]:
            eid = (config.sensors.get("ev_phase_mode_entity") or "").strip()
            if eid:
                orchestrator.ha.call_service("input_select", "select_option", {"entity_id": eid, "option": updates["phase_mode"]})
        if "single_phase" in updates and updates["single_phase"]:
            eid = (config.sensors.get("ev_single_phase_entity") or "").strip()
            if eid:
                orchestrator.ha.call_service("input_select", "select_option", {"entity_id": eid, "option": updates["single_phase"]})

    result = await asyncio.to_thread(orchestrator.run_once)
    return _attach_meta(result)


@app.get("/api/departures")
async def list_departures() -> dict[str, Any]:
    status = orchestrator.last_output or await asyncio.to_thread(orchestrator.run_once)
    return {
        "departures": orchestrator.departures.list_all(),
        "impacts": status.get("departure_impacts", []),
    }


@app.post("/api/departures")
async def create_departure(payload: DeparturePayload) -> dict[str, Any]:
    try:
        item = orchestrator.departures.add(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid departure_time: {exc}") from exc
    result = await asyncio.to_thread(orchestrator.run_once)
    return {"created": item, "status": _attach_meta(result)}


@app.put("/api/departures/{dep_id}")
async def update_departure(dep_id: str, payload: DeparturePatch) -> dict[str, Any]:
    try:
        updated = orchestrator.departures.update(dep_id, payload.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid departure_time: {exc}") from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Departure not found")
    result = await asyncio.to_thread(orchestrator.run_once)
    return {"updated": updated, "status": _attach_meta(result)}


@app.delete("/api/departures/{dep_id}")
async def delete_departure(dep_id: str) -> dict[str, Any]:
    if not orchestrator.departures.delete(dep_id):
        raise HTTPException(status_code=404, detail="Departure not found")
    result = await asyncio.to_thread(orchestrator.run_once)
    return {"deleted": dep_id, "status": _attach_meta(result)}


@app.post("/api/departures/import-ha")
async def import_ha_departures() -> dict[str, Any]:
    def _do_import() -> tuple[int, dict[str, Any]]:
        orchestrator.ha.clear_cache()
        orchestrator.ha.get_all_states()
        count = orchestrator.departures.import_from_ha_helpers(only_if_empty=False)
        res = orchestrator.run_once()
        return count, res

    count, result = await asyncio.to_thread(_do_import)
    return {"imported": count, "status": _attach_meta(result)}

"""
Smart Traffic System — FastAPI Application Entry Point
======================================================
Startup sequence:
  1. Verify all DB tables exist   → error with setup instructions if not
  2. Load YOLOv8 ML model         → warn if unavailable, continue
  3. Mount all routers
  4. Start background decision loop (per active junction, every 30s)
"""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import verify_schema, get_db, AsyncSessionLocal
from app.ml.detector import get_detector
from app.models.traffic import Junction
from app.services.decision_engine import compute_signal_decision, compute_speed_decision
from app.routers.junctions import router as junctions_router
from app.routers.detections import router as detections_router
from app.routers.decisions import router as decisions_router
from app.routers.incidents import incidents_router, emergency_router

import structlog

logger = structlog.get_logger()

# ── WebSocket connection manager ──────────────────────────
class ConnectionManager:
    def __init__(self):
        self.active: dict[str, list[WebSocket]] = {}  # junction_id → [ws, ...]

    async def connect(self, junction_id: str, ws: WebSocket):
        await ws.accept()
        self.active.setdefault(junction_id, []).append(ws)
        logger.info(f"WS connected for junction {junction_id}")

    def disconnect(self, junction_id: str, ws: WebSocket):
        if junction_id in self.active:
            self.active[junction_id].discard(ws)

    async def broadcast(self, junction_id: str, data: dict):
        dead = []
        for ws in self.active.get(junction_id, []):
            try:
                await ws.send_json(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.active[junction_id].remove(ws)


ws_manager = ConnectionManager()


# ── Background decision loop ──────────────────────────────
async def decision_loop():
    """
    Every 30 seconds, run a decision cycle for every active junction.
    Pushes result over WebSocket to any connected dashboard clients.
    """
    logger.info("Background decision loop started")
    while True:
        try:
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(Junction).where(Junction.status == "active")
                )
                junctions = result.scalars().all()

            for junction in junctions:
                try:
                    async with AsyncSessionLocal() as db:
                        if junction.scenario_type == "junction":
                            decision = await compute_signal_decision(db, junction.id)
                        else:
                            decision = await compute_speed_decision(db, junction.id)
                        await db.commit()

                    # Push to WebSocket subscribers
                    await ws_manager.broadcast(junction.id, {
                        "type":     "decision",
                        "payload":  decision,
                        "ts":       datetime.now(timezone.utc).isoformat(),
                    })
                except Exception as e:
                    logger.error(f"Decision loop error for {junction.id}: {e}")

        except Exception as e:
            logger.error(f"Decision loop outer error: {e}")

        await asyncio.sleep(30)


# ── Lifespan (startup / shutdown) ─────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── STARTUP ───────────────────────────────────────────
    logger.info("Starting Smart Traffic System...")

    # 1. Verify DB schema — RAISES on missing tables
    await verify_schema()

    # 2. Load ML model (non-fatal if unavailable)
    detector = get_detector()
    detector.load()
    if not detector.ready:
        logger.warning(
            "YOLOv8 model failed to load. "
            "Frame analysis endpoints will return zero counts. "
            "Install torch + ultralytics to enable ML."
        )

    # 3. Start background decision loop
    loop_task = asyncio.create_task(decision_loop())
    logger.info("Smart Traffic System started successfully")

    yield

    # ── SHUTDOWN ──────────────────────────────────────────
    loop_task.cancel()
    try:
        await loop_task
    except asyncio.CancelledError:
        pass
    logger.info("Smart Traffic System shut down cleanly")


# ── App factory ───────────────────────────────────────────
app = FastAPI(
    title="Smart Traffic Management System",
    description=(
        "Enterprise POC for AI-driven traffic signal control and "
        "dynamic speed limit management. "
        "Two scenarios: traffic junction (signal phase) and unilane road (VSL)."
    ),
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],     # tighten in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Routers ───────────────────────────────────────────────
app.include_router(junctions_router)
app.include_router(detections_router)
app.include_router(decisions_router)
app.include_router(incidents_router)
app.include_router(emergency_router)


# ── Health check ──────────────────────────────────────────
@app.get("/health", tags=["System"])
async def health(db: AsyncSession = Depends(get_db)):
    """
    Health check used by Docker / Kubernetes liveness probes.
    Returns DB connectivity, ML model status, and active site count.
    """
    db_ok     = False
    site_count = 0
    try:
        await db.execute(text("SELECT 1"))
        db_ok = True
        result = await db.execute(
            select(Junction).where(Junction.status == "active")
        )
        site_count = len(result.scalars().all())
    except Exception:
        pass

    detector = get_detector()
    return {
        "status":       "ok" if db_ok else "degraded",
        "db_ok":        db_ok,
        "ml_ready":     detector.ready,
        "active_sites": site_count,
        "version":      "1.0.0",
        "env":          settings.APP_ENV,
        "ts":           datetime.now(timezone.utc).isoformat(),
    }


@app.get("/", tags=["System"])
async def root():
    return {
        "service": "Smart Traffic Management System",
        "docs":    "/docs",
        "health":  "/health",
    }


# ── WebSocket: live dashboard feed ────────────────────────
@app.websocket("/ws/{junction_id}")
async def websocket_feed(junction_id: str, websocket: WebSocket):
    """
    Connect to receive live decision updates for a junction.
    Messages pushed every ~30 seconds by the background loop.
    Format: { "type": "decision", "payload": {...}, "ts": "..." }

    Usage (JavaScript):
      const ws = new WebSocket("ws://localhost:8000/ws/<junction_id>");
      ws.onmessage = (e) => console.log(JSON.parse(e.data));
    """
    await ws_manager.connect(junction_id, websocket)
    try:
        # Send current state immediately on connect
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Junction).where(Junction.id == junction_id))
            junction = result.scalar_one_or_none()
        if junction:
            await websocket.send_json({
                "type":    "connected",
                "junction": junction_id,
                "scenario": junction.scenario_type,
                "ts":       datetime.now(timezone.utc).isoformat(),
            })
        while True:
            # Keep connection alive — client can send pings
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        ws_manager.disconnect(junction_id, websocket)


# ── Entry point (run directly) ─────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=settings.APP_DEBUG,
        log_level="info",
    )
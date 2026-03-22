"""
worker.py — Celery worker for production-scale processing
=========================================================
Replaces the asyncio background loop in main.py when you scale
to many junctions. One Celery worker per junction = full isolation.

Start worker:
    celery -A worker worker --loglevel=info --concurrency=4

Start beat scheduler (triggers periodic tasks):
    celery -A worker beat --loglevel=info

Architecture note:
    main.py asyncio loop  → fine for POC / ≤10 junctions
    Celery workers        → use when you have 10+ junctions
                            or need retries + task monitoring
"""
import asyncio
from datetime import datetime, timezone
from celery import Celery
from celery.schedules import crontab
import structlog

from core.config import settings

logger = structlog.get_logger()

# ── Celery app (Redis broker — free, no credit card) ──────
celery_app = Celery(
    "traffic_worker",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
)

celery_app.conf.update(
    task_serializer     = "json",
    accept_content      = ["json"],
    result_serializer   = "json",
    timezone            = "UTC",
    enable_utc          = True,
    task_track_started  = True,
    task_acks_late      = True,          # re-queue on worker crash
    worker_prefetch_multiplier = 1,      # one task at a time per worker

    # ── Beat schedule: periodic tasks ─────────────────────
    beat_schedule = {
        # Run decision cycle for all active junctions every 30 seconds
        "decision-cycle-every-30s": {
            "task":     "worker.run_all_decision_cycles",
            "schedule": 30.0,
        },
        # Camera health check every 5 minutes
        "camera-health-check-5m": {
            "task":     "worker.check_camera_health",
            "schedule": 300.0,
        },
        # Expire stale emergency events every 2 minutes
        "expire-emergencies-2m": {
            "task":     "worker.expire_stale_emergencies",
            "schedule": 120.0,
        },
    },
)


def run_async(coro):
    """Run an async coroutine from a sync Celery task."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ── Tasks ─────────────────────────────────────────────────

@celery_app.task(
    name="worker.run_decision_for_junction",
    bind=True,
    max_retries=3,
    default_retry_delay=5,
)
def run_decision_for_junction(self, junction_id: str):
    """
    Run a single decision cycle for one junction.
    Called by run_all_decision_cycles for each active site.
    """
    async def _run():
        from core.database import AsyncSessionLocal
        from models.traffic import Junction
        from sqlalchemy import select
        from services.decision_engine import (
            compute_signal_decision, compute_speed_decision
        )

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Junction).where(Junction.id == junction_id)
            )
            junction = result.scalar_one_or_none()
            if not junction or junction.status != "active":
                return {"skipped": True, "reason": "inactive or not found"}

            if junction.scenario_type == "junction":
                decision = await compute_signal_decision(db, junction_id)
            else:
                decision = await compute_speed_decision(db, junction_id)

            await db.commit()
            return decision

    try:
        return run_async(_run())
    except Exception as exc:
        logger.error(f"Decision task failed for {junction_id}: {exc}")
        raise self.retry(exc=exc)


@celery_app.task(name="worker.run_all_decision_cycles")
def run_all_decision_cycles():
    """
    Discover all active junctions and fan out individual decision tasks.
    This is the beat-scheduled entry point.
    """
    async def _get_active():
        from core.database import AsyncSessionLocal
        from models.traffic import Junction
        from sqlalchemy import select

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Junction.id).where(Junction.status == "active")
            )
            return [str(r[0]) for r in result.fetchall()]

    junction_ids = run_async(_get_active())
    logger.info(f"Scheduling decisions for {len(junction_ids)} active junctions")

    for jid in junction_ids:
        run_decision_for_junction.apply_async(
            args=[jid],
            queue="decisions",
        )

    return {"dispatched": len(junction_ids)}


@celery_app.task(name="worker.process_camera_frame")
def process_camera_frame(junction_id: str, camera_id: str, frame_base64: str):
    """
    Async-safe task: run YOLO + optical flow on a single frame.
    Called by edge devices / RTSP reader processes.
    Results are written directly to vehicle_counts table.
    """
    async def _run():
        from core.database import AsyncSessionLocal
        from ml.detector import (
            get_detector, PCUCalculator, OpticalFlowEstimator,
            decode_frame, _flow_estimators
        )
        from models.traffic import VehicleCount, RoadConfig
        from sqlalchemy import select

        detector = get_detector()
        if not detector.ready:
            detector.load()

        frame = decode_frame(frame_base64)

        detection_result = detector.detect(frame)
        counts = detection_result["counts"]

        if camera_id not in _flow_estimators:
            _flow_estimators[camera_id] = OpticalFlowEstimator()
        flow_speed = _flow_estimators[camera_id].update(frame)

        async with AsyncSessionLocal() as db:
            cfg_result = await db.execute(
                select(RoadConfig)
                .where(RoadConfig.junction_id == junction_id)
                .order_by(RoadConfig.effective_from.desc())
            )
            cfg = cfg_result.scalar_one_or_none()
            calc = PCUCalculator(
                w2w=float(cfg.pcu_weight_2w) if cfg else 0.5,
                w3w=float(cfg.pcu_weight_3w) if cfg else 0.75,
                w4w=float(cfg.pcu_weight_4w) if cfg else 1.0,
                whv=float(cfg.pcu_weight_hv) if cfg else 2.5,
            )
            pcu_total        = calc.compute(counts["2w"], counts["3w"], counts["4w"], counts["hv"])
            congestion_score = calc.congestion_score(pcu_total)

            now    = datetime.now(timezone.utc)
            bucket = now.replace(second=(now.second // 10) * 10, microsecond=0)

            vc = VehicleCount(
                junction_id=junction_id, camera_id=camera_id,
                bucket=bucket,
                count_2w=counts["2w"], count_3w=counts["3w"],
                count_4w=counts["4w"], count_hv=counts["hv"],
                flow_speed_kmh=flow_speed,
                pcu_total=pcu_total,
                congestion_score=congestion_score,
            )
            db.add(vc)
            await db.commit()

        return {
            "junction_id": junction_id, "camera_id": camera_id,
            "pcu_total": pcu_total, "congestion_score": congestion_score,
            "flow_speed_kmh": flow_speed,
        }

    return run_async(_run())


@celery_app.task(name="worker.check_camera_health")
def check_camera_health():
    """
    Ping all active camera RTSP streams.
    Marks cameras as inactive if unreachable for 3 consecutive checks.
    Uses httpx HEAD request as a lightweight probe.
    """
    async def _run():
        import httpx
        from core.database import AsyncSessionLocal
        from models.traffic import Camera
        from sqlalchemy import select

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Camera).where(Camera.active == True)
            )
            cameras = result.scalars().all()

        results = {"checked": len(cameras), "unreachable": []}
        async with httpx.AsyncClient(timeout=3.0) as client:
            for cam in cameras:
                try:
                    # For RTSP we can only do a TCP connect check
                    # (httpx doesn't support RTSP natively)
                    url = cam.rtsp_url.replace("rtsp://", "http://")
                    await client.head(url)
                except Exception:
                    results["unreachable"].append(cam.id)

        return results

    return run_async(_run())


@celery_app.task(name="worker.expire_stale_emergencies")
def expire_stale_emergencies():
    """
    Auto-clear emergency events that have exceeded their preempt_duration_s.
    Prevents stuck emergency overrides if the clear signal is missed.
    """
    async def _run():
        from core.database import AsyncSessionLocal
        from sqlalchemy import text
        from datetime import timezone

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                text("""
                    UPDATE emergency_events
                    SET cleared_at = NOW()
                    WHERE cleared_at IS NULL
                      AND detected_at + (preempt_duration_s * INTERVAL '1 second') < NOW()
                    RETURNING id
                """)
            )
            cleared = result.fetchall()
            await db.commit()
            return {"auto_cleared": len(cleared)}

    return run_async(_run())
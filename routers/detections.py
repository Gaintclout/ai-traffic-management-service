"""
Router: /api/detections
Ingest vehicle counts and trigger ML frame analysis.
"""
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text
from typing import List

from core.database import get_db
from models.traffic import VehicleCount, Camera, RoadConfig
from schemas.traffic import (
    VehicleCountCreate, VehicleCountOut,
    FrameAnalysisRequest, FrameAnalysisResult,
    LanePCUSummary,
)
from ml.detector import (
    get_detector, get_anomaly_detector,
    PCUCalculator, OpticalFlowEstimator,
    decode_frame,
)

router = APIRouter(prefix="/api/detections", tags=["Detections"])

# Per-camera optical flow estimators (keyed by camera_id)
_flow_estimators: dict[str, OpticalFlowEstimator] = {}


@router.post("/ingest", response_model=VehicleCountOut, status_code=201)
async def ingest_vehicle_count(
    junction_id: str,
    payload: VehicleCountCreate,
    db: AsyncSession = Depends(get_db)
):
    """
    Ingest pre-computed vehicle counts (e.g. from edge device or Celery worker).
    Bucket is truncated to 10-second intervals before storage.
    """
    # Validate camera belongs to junction
    cam_result = await db.execute(
        select(Camera).where(Camera.id == payload.camera_id, Camera.junction_id == junction_id)
    )
    if not cam_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Camera not found on this junction")

    # Get PCU weights from road_config
    cfg_result = await db.execute(
        select(RoadConfig)
        .where(RoadConfig.junction_id == junction_id)
        .order_by(RoadConfig.effective_from.desc())
    )
    cfg = cfg_result.scalar_one_or_none()
    weights = {
        "w2w": float(cfg.pcu_weight_2w) if cfg else 0.5,
        "w3w": float(cfg.pcu_weight_3w) if cfg else 0.75,
        "w4w": float(cfg.pcu_weight_4w) if cfg else 1.0,
        "whv": float(cfg.pcu_weight_hv) if cfg else 2.5,
    }

    calc      = PCUCalculator(**weights)
    pcu_total = payload.pcu_total or calc.compute(
        payload.count_2w, payload.count_3w, payload.count_4w, payload.count_hv
    )
    congestion = payload.congestion_score or calc.congestion_score(pcu_total)

    # Truncate bucket to 10-second interval
    b = payload.bucket
    bucket = b.replace(second=(b.second // 10) * 10, microsecond=0)

    vc = VehicleCount(
        junction_id      = junction_id,
        camera_id        = payload.camera_id,
        bucket           = bucket,
        count_2w         = payload.count_2w,
        count_3w         = payload.count_3w,
        count_4w         = payload.count_4w,
        count_hv         = payload.count_hv,
        flow_speed_kmh   = payload.flow_speed_kmh,
        pcu_total        = pcu_total,
        congestion_score = congestion,
    )
    db.add(vc)
    await db.commit()
    await db.refresh(vc)
    return vc


@router.post("/analyse-frame", response_model=FrameAnalysisResult)
async def analyse_frame(
    payload: FrameAnalysisRequest,
    db: AsyncSession = Depends(get_db)
):
    """
    Run the full ML pipeline on a single base64-encoded camera frame.
    Performs YOLO detection + optical flow + PCU calculation.
    Automatically ingests the result into vehicle_counts.
    """
    detector = get_detector()
    anomaly  = get_anomaly_detector()

    # Decode frame
    try:
        frame = decode_frame(payload.frame_base64)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    h, w = frame.shape[:2]

    # Run YOLO detection
    detection_result = detector.detect(frame)
    counts     = detection_result["counts"]
    detections = detection_result["detections"]

    # Optical flow speed estimate
    cam_id = payload.camera_id
    if cam_id not in _flow_estimators:
        _flow_estimators[cam_id] = OpticalFlowEstimator()
    flow_speed = _flow_estimators[cam_id].update(frame)

    # PCU weights from DB
    cfg_result = await db.execute(
        select(RoadConfig)
        .where(RoadConfig.junction_id == payload.junction_id)
        .order_by(RoadConfig.effective_from.desc())
    )
    cfg = cfg_result.scalar_one_or_none()
    calc = PCUCalculator(
        w2w=float(cfg.pcu_weight_2w) if cfg else 0.5,
        w3w=float(cfg.pcu_weight_3w) if cfg else 0.75,
        w4w=float(cfg.pcu_weight_4w) if cfg else 1.0,
        whv=float(cfg.pcu_weight_hv) if cfg else 2.5,
    )
    pcu_total      = calc.compute(counts["2w"], counts["3w"], counts["4w"], counts["hv"])
    congestion_score = calc.congestion_score(pcu_total)

    # Anomaly flags — auto-create incidents
    encroachment = anomaly.detect_encroachment(detections, w)
    possible_acc = anomaly.detect_stopped_vehicles([], detections, flow_speed)

    now    = datetime.now(timezone.utc)
    bucket = now.replace(second=(now.second // 10) * 10, microsecond=0)

    vc = VehicleCount(
        junction_id      = payload.junction_id,
        camera_id        = payload.camera_id,
        bucket           = bucket,
        count_2w         = counts["2w"],
        count_3w         = counts["3w"],
        count_4w         = counts["4w"],
        count_hv         = counts["hv"],
        flow_speed_kmh   = flow_speed,
        pcu_total        = pcu_total,
        congestion_score = congestion_score,
    )
    db.add(vc)
    await db.commit()

    return FrameAnalysisResult(
        camera_id        = payload.camera_id,
        junction_id      = payload.junction_id,
        count_2w         = counts["2w"],
        count_3w         = counts["3w"],
        count_4w         = counts["4w"],
        count_hv         = counts["hv"],
        flow_speed_kmh   = flow_speed,
        pcu_total        = pcu_total,
        congestion_score = congestion_score,
        detections       = detections,
        processed_at     = now,
    )


@router.get("/{junction_id}/live-pcu", response_model=List[LanePCUSummary])
async def live_pcu(junction_id: str, db: AsyncSession = Depends(get_db)):
    """
    Live PCU per lane (last 30 seconds).
    Called by the decision engine and dashboard.
    """
    result = await db.execute(
        text("""
            SELECT
                c.lane_direction,
                COALESCE(SUM(vc.pcu_total), 0)    AS lane_pcu,
                AVG(vc.flow_speed_kmh)            AS avg_speed_kmh,
                MAX(vc.congestion_score)          AS congestion
            FROM cameras c
            LEFT JOIN vehicle_counts vc
                   ON vc.camera_id = c.id
                  AND vc.bucket >= NOW() - INTERVAL '30 seconds'
            WHERE c.junction_id = :jid AND c.active = TRUE
            GROUP BY c.lane_direction
            ORDER BY lane_pcu DESC
        """),
        {"jid": junction_id}
    )
    rows = result.fetchall()
    return [
        LanePCUSummary(
            lane_direction = r[0],
            lane_pcu       = float(r[1]),
            avg_speed_kmh  = float(r[2]) if r[2] else None,
            congestion     = float(r[3]) if r[3] else None,
        )
        for r in rows
    ]


@router.get("/{junction_id}/trend")
async def vehicle_trend(junction_id: str, hours: int = 1, db: AsyncSession = Depends(get_db)):
    """1-minute rolling trend from the continuous aggregate view."""
    result = await db.execute(
        text("""
            SELECT minute, total_pcu, avg_speed_kmh, max_congestion
            FROM vehicle_counts_1min
            WHERE junction_id = :jid
              AND minute >= NOW() - INTERVAL '1 hour' * :hours
            ORDER BY minute DESC
        """),
        {"jid": junction_id, "hours": hours}
    )
    rows = result.fetchall()
    return [
        {
            "minute":         r[0].isoformat(),
            "total_pcu":      float(r[1]) if r[1] else 0,
            "avg_speed_kmh":  float(r[2]) if r[2] else None,
            "max_congestion": float(r[3]) if r[3] else None,
        }
        for r in rows
    ]


@router.get("/{junction_id}/breakdown")
async def vehicle_breakdown(junction_id: str, hours: int = 24, db: AsyncSession = Depends(get_db)):
    """Hourly vehicle type breakdown — for analytics dashboard."""
    result = await db.execute(
        text("""
            SELECT
                time_bucket('1 hour', bucket) AS hour,
                SUM(count_2w)   AS tw,
                SUM(count_3w)   AS three_w,
                SUM(count_4w)   AS four_w,
                SUM(count_hv)   AS hv,
                SUM(pcu_total)  AS pcu
            FROM vehicle_counts
            WHERE junction_id = :jid
              AND bucket >= NOW() - INTERVAL '1 hour' * :hours
            GROUP BY hour
            ORDER BY hour DESC
        """),
        {"jid": junction_id, "hours": hours}
    )
    rows = result.fetchall()
    return [
        {
            "hour":    r[0].isoformat(),
            "2w":      int(r[1] or 0),
            "3w":      int(r[2] or 0),
            "4w":      int(r[3] or 0),
            "hv":      int(r[4] or 0),
            "pcu":     float(r[5] or 0),
        }
        for r in rows
    ]
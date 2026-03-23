"""
Decision Engine
===============
Computes signal phase (junction) or dynamic speed limit (unilane)
from live DB state. Called by the background processor every cycle.

Design:
  1. Check emergency preemption  → hard override, skip everything else
  2. Check active incidents       → suppress speed / force red
  3. Compute lane PCU             → weighted vote on which lane gets green
  4. Check bottleneck             → extend green on congested lane
  5. Compute final decision       → persist to signal_decisions / speed_decisions
"""
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
import structlog

from models.traffic import SignalDecision, SpeedDecision, RoadConfig, Junction
from schemas.traffic import TriggerReason
from core.config import settings
from ml.decision_model import get_decision_model
from services.weather import weather_service

logger = structlog.get_logger()


# ── Signal phase durations (seconds) ─────────────────────
MIN_GREEN_S       = 15
MAX_GREEN_S       = 90
BASE_GREEN_S      = 30
YELLOW_DURATION_S = 5
EMERGENCY_GREEN_S = 120     # emergency vehicle gets 2-minute clear
QUEUE_LOOKBACK_CAP_S = 300  # treat unsignalled demand as a rolling backlog up to 5 minutes
ALL_RED_HOLD_S    = 30

# ── Speed limit thresholds ────────────────────────────────
CONGESTION_SPEED_REDUCTION = 0.6   # multiply official cap by this when congested
BOTTLENECK_SPEED_REDUCTION = 0.4
ACCIDENT_SPEED_REDUCTION   = 0.25


async def check_emergency(db: AsyncSession, junction_id: str) -> Optional[dict]:
    """Returns the open emergency event if one exists, else None."""
    result = await db.execute(
        text("""
            SELECT id, vehicle_type, direction, preempt_duration_s, detected_at
            FROM emergency_events
            WHERE junction_id = :jid AND cleared_at IS NULL
            ORDER BY detected_at DESC
            LIMIT 1
        """),
        {"jid": junction_id}
    )
    row = result.fetchone()
    if row:
        return dict(row._mapping)
    return None


async def get_lane_pcu(db: AsyncSession, junction_id: str) -> list[dict]:
    """
    Demand-aware PCU per lane.
    Instead of only the last 30 seconds, use a lane-specific lookback window based
    on how long the lane has been waiting since its last green. This better reflects
    queue buildup during long red phases.
    """
    result = await db.execute(
        text("""
            SELECT
                c.lane_direction,
                LEAST(
                    GREATEST(
                        COALESCE(EXTRACT(EPOCH FROM (NOW() - lg.last_green_at)), 30),
                        30
                    ),
                    :lookback_cap_s
                )                                    AS wait_seconds,
                COALESCE(SUM(vc.pcu_total), 0)       AS lane_pcu,
                AVG(vc.flow_speed_kmh)               AS avg_speed_kmh,
                MAX(vc.congestion_score)             AS congestion
            FROM cameras c
            LEFT JOIN LATERAL (
                SELECT sd.decided_at AS last_green_at
                FROM signal_decisions sd
                WHERE sd.junction_id = :jid
                  AND sd.phase = 'green'
                  AND (
                        sd.factor_snapshot ->> 'winning_lane' = c.lane_direction
                     OR sd.factor_snapshot ->> 'emergency_direction' = c.lane_direction
                  )
                ORDER BY sd.decided_at DESC
                LIMIT 1
            ) lg ON TRUE
            LEFT JOIN vehicle_counts vc
                   ON vc.camera_id = c.id
                  AND vc.bucket >= NOW() - (
                        LEAST(
                            GREATEST(
                                COALESCE(EXTRACT(EPOCH FROM (NOW() - lg.last_green_at)), 30),
                                30
                            ),
                            :lookback_cap_s
                        ) * INTERVAL '1 second'
                  )
                  AND vc.junction_id = :jid
            WHERE c.junction_id = :jid AND c.active = TRUE
            GROUP BY c.lane_direction, lg.last_green_at
            ORDER BY lane_pcu DESC
        """),
        {"jid": junction_id, "lookback_cap_s": QUEUE_LOOKBACK_CAP_S}
    )
    return [dict(r._mapping) for r in result.fetchall()]


async def check_bottleneck(db: AsyncSession, junction_id: str) -> list[str]:
    """Returns lane directions that are bottlenecked."""
    result = await db.execute(
        text("""
            SELECT c.lane_direction
            FROM vehicle_counts vc
            JOIN cameras c ON c.id = vc.camera_id
            WHERE vc.junction_id = :jid
              AND vc.bucket >= NOW() - INTERVAL '2 minutes'
            GROUP BY c.lane_direction
            HAVING AVG(vc.congestion_score) > 0.75
               AND AVG(vc.flow_speed_kmh) < 10.0
        """),
        {"jid": junction_id}
    )
    return [r[0] for r in result.fetchall()]


async def get_active_incidents(db: AsyncSession, junction_id: str) -> list[dict]:
    result = await db.execute(
        text("""
            SELECT incident_type, severity
            FROM incidents
            WHERE junction_id = :jid AND resolved = FALSE
        """),
        {"jid": junction_id}
    )
    return [dict(r._mapping) for r in result.fetchall()]


async def get_road_config(db: AsyncSession, junction_id: str) -> Optional[dict]:
    result = await db.execute(
        text("""
            SELECT official_speed_cap_kmh, road_width_m, lanes,
                   pcu_weight_2w, pcu_weight_3w, pcu_weight_4w, pcu_weight_hv
            FROM road_config
            WHERE junction_id = :jid
            ORDER BY effective_from DESC
            LIMIT 1
        """),
        {"jid": junction_id}
    )
    row = result.fetchone()
    return dict(row._mapping) if row else None


def _lane_green_duration(
    lane_pcu: float,
    is_bottleneck: bool,
    wait_seconds: int = 30,
    ml_score: float = 0.0,
) -> int:
    duration = int(min(max(BASE_GREEN_S * (lane_pcu / 20.0), MIN_GREEN_S), MAX_GREEN_S))
    duration += min(wait_seconds // 45, 10)
    duration += min(int(ml_score * 12), 12)
    if is_bottleneck:
        duration = min(duration + 20, MAX_GREEN_S)
    return min(duration, MAX_GREEN_S)


def _build_cycle_plan(
    lanes: list[dict],
    bottlenecks: list[str],
    lane_scores: Optional[dict[str, float]] = None,
) -> dict:
    lane_timings: dict[str, dict] = {}
    total_cycle_s = 0

    for lane in lanes:
        direction = str(lane["lane_direction"])
        lane_pcu = float(lane["lane_pcu"] or 0)
        wait_s = int(float(lane.get("wait_seconds") or 30))
        green_s = _lane_green_duration(
            lane_pcu,
            direction in bottlenecks,
            wait_seconds=wait_s,
            ml_score=float((lane_scores or {}).get(direction, 0.0)),
        )
        lane_timings[direction] = {
            "queue_pcu": round(lane_pcu, 2),
            "wait_seconds": wait_s,
            "ml_score": round(float((lane_scores or {}).get(direction, 0.0)), 4),
            "green_duration_s": green_s,
            "yellow_duration_s": YELLOW_DURATION_S,
            "red_duration_s": 0,
        }
        total_cycle_s += green_s + YELLOW_DURATION_S

    for direction, lane_data in lane_timings.items():
        lane_data["red_duration_s"] = max(total_cycle_s - lane_data["green_duration_s"], 0)

    return {
        "cycle_duration_s": total_cycle_s,
        "lane_timings": lane_timings,
    }


async def get_junction_context(db: AsyncSession, junction_id: str) -> Optional[dict]:
    result = await db.execute(
        text("""
            SELECT lat, lng
            FROM junctions
            WHERE id = :jid
            LIMIT 1
        """),
        {"jid": junction_id}
    )
    row = result.fetchone()
    return dict(row._mapping) if row else None


# ── Junction decision ─────────────────────────────────────

async def compute_signal_decision(db: AsyncSession, junction_id: str) -> dict:
    """
    Core algorithm for Scenario 1 (traffic junction).
    Returns a dict ready to insert into signal_decisions.
    """
    # Step 1: emergency override
    emergency = await check_emergency(db, junction_id)
    if emergency:
        snapshot = {
            "emergency_vehicle":  emergency["vehicle_type"],
            "emergency_direction": emergency["direction"],
            "cycle_duration_s": EMERGENCY_GREEN_S,
            "lane_timings": {
                emergency["direction"]: {
                    "green_duration_s": EMERGENCY_GREEN_S,
                    "yellow_duration_s": 0,
                    "red_duration_s": 0,
                }
            },
        }
        decision = SignalDecision(
            junction_id        = junction_id,
            decided_at         = datetime.now(timezone.utc),
            phase              = "green",
            green_duration_s   = EMERGENCY_GREEN_S,
            trigger_reason     = TriggerReason.emergency,
            emergency_override = True,
            factor_snapshot    = snapshot,
        )
        db.add(decision)
        await db.flush()
        logger.info(f"Emergency override for junction {junction_id}")
        return _decision_result(decision, "junction")

    # Step 2: gather inputs
    lanes       = await get_lane_pcu(db, junction_id)
    bottlenecks = await check_bottleneck(db, junction_id)
    incidents   = await get_active_incidents(db, junction_id)
    junction_ctx = await get_junction_context(db, junction_id)
    weather = (
        await weather_service.get_conditions(junction_ctx["lat"], junction_ctx["lng"])
        if junction_ctx and junction_ctx.get("lat") is not None and junction_ctx.get("lng") is not None
        else {"category": "clear", "speed_factor": 1.0}
    )

    has_critical_incident = any(
        i["severity"] in ("high", "critical") for i in incidents
    )

    # Step 3: force red if critical incident
    if has_critical_incident:
        decision = SignalDecision(
            junction_id      = junction_id,
            decided_at       = datetime.now(timezone.utc),
            phase            = "red",
            green_duration_s = None,
            trigger_reason   = TriggerReason.accident,
            factor_snapshot  = {
                "incidents": incidents,
                "intersection_hold_s": ALL_RED_HOLD_S,
                "cycle_duration_s": ALL_RED_HOLD_S,
                "lane_timings": {
                    lane["lane_direction"]: {
                        "green_duration_s": 0,
                        "yellow_duration_s": 0,
                        "red_duration_s": ALL_RED_HOLD_S,
                        "queue_pcu": round(float(lane["lane_pcu"] or 0), 2),
                        "wait_seconds": int(float(lane.get("wait_seconds") or 30)),
                    }
                    for lane in lanes
                },
            },
        )
        db.add(decision)
        await db.flush()
        return _decision_result(decision, "junction")

    # Step 4: PCU-based phase selection
    lane_scores: dict[str, float] = {}
    lane_features: dict[str, dict] = {}
    if settings.ML_USE_DECISION_MODEL:
        decision_model = get_decision_model()
        weather_risk = 1.0 - float(weather.get("speed_factor", 1.0))
        incident_pressure = min(len(incidents) / 3.0, 1.0)
        for lane in lanes:
            direction = str(lane["lane_direction"])
            features = {
                "queue_pcu": float(lane["lane_pcu"] or 0.0),
                "wait_seconds": float(lane.get("wait_seconds") or 30.0),
                "avg_speed_kmh": float(lane.get("avg_speed_kmh") or 0.0),
                "congestion": float(lane.get("congestion") or 0.0),
                "is_bottleneck": 1.0 if direction in bottlenecks else 0.0,
                "weather_risk": weather_risk,
                "incident_pressure": incident_pressure,
            }
            lane_features[direction] = features
            lane_scores[direction] = decision_model.score_lane(features)

        lanes = sorted(
            lanes,
            key=lambda lane: (
                lane_scores.get(str(lane["lane_direction"]), 0.0),
                float(lane["lane_pcu"] or 0.0),
                float(lane.get("wait_seconds") or 0.0),
            ),
            reverse=True,
        )

    cycle_plan = _build_cycle_plan(lanes, bottlenecks, lane_scores=lane_scores)
    snapshot = {
        l["lane_direction"]: float(l["lane_pcu"]) for l in lanes
    }
    snapshot["lane_wait_seconds"] = {
        l["lane_direction"]: int(float(l.get("wait_seconds") or 30)) for l in lanes
    }
    snapshot["decision_mode"] = "ml_scored" if settings.ML_USE_DECISION_MODEL else "rule_based"
    snapshot["lane_ml_scores"] = {k: round(v, 4) for k, v in lane_scores.items()}
    snapshot["lane_features"] = lane_features
    snapshot["weather"] = weather
    snapshot["lane_timings"] = cycle_plan["lane_timings"]
    snapshot["cycle_duration_s"] = cycle_plan["cycle_duration_s"]

    if not lanes or all(float(l["lane_pcu"]) == 0 for l in lanes):
        # No traffic — give short scheduled green
        phase    = "green"
        duration = MIN_GREEN_S
        reason   = TriggerReason.scheduled
    else:
        # Highest PCU lane wins; bottleneck extends its green
        top_lane  = lanes[0]
        direction = top_lane["lane_direction"]
        duration = int(snapshot["lane_timings"][direction]["green_duration_s"])

        if direction in bottlenecks:
            reason   = TriggerReason.bottleneck
        else:
            reason   = TriggerReason.vehicle_count

        phase = "green"
        snapshot["winning_lane"] = direction
        snapshot["bottlenecks"]  = bottlenecks

    decision = SignalDecision(
        junction_id      = junction_id,
        decided_at       = datetime.now(timezone.utc),
        phase            = phase,
        green_duration_s = duration,
        trigger_reason   = reason,
        factor_snapshot  = snapshot,
    )
    db.add(decision)
    await db.flush()
    logger.info(f"Signal decision for {junction_id}: {phase} {duration}s ({reason})")
    return _decision_result(decision, "junction")


# ── Unilane speed decision ────────────────────────────────

async def compute_speed_decision(db: AsyncSession, junction_id: str) -> dict:
    """
    Core algorithm for Scenario 2 (unilane road).
    Returns a dict ready to insert into speed_decisions.
    """
    road_cfg  = await get_road_config(db, junction_id)
    cap       = road_cfg["official_speed_cap_kmh"] if road_cfg else 60
    lanes_data = await get_lane_pcu(db, junction_id)
    incidents  = await get_active_incidents(db, junction_id)
    emergency  = await check_emergency(db, junction_id)

    snapshot: dict = {"official_cap_kmh": cap}

    # Emergency: drop to minimum
    if emergency:
        applied   = max(int(cap * 0.25), 20)
        reason    = TriggerReason.emergency
        snapshot["emergency"] = emergency["vehicle_type"]
    # Critical accident: heavy reduction
    elif any(i["severity"] == "critical" for i in incidents):
        applied   = max(int(cap * ACCIDENT_SPEED_REDUCTION), 20)
        reason    = TriggerReason.accident
        snapshot["incidents"] = incidents
    # Bottleneck
    elif lanes_data and float(lanes_data[0].get("congestion") or 0) > 0.75:
        applied   = max(int(cap * BOTTLENECK_SPEED_REDUCTION), 20)
        reason    = TriggerReason.bottleneck
    # Moderate congestion
    elif lanes_data and float(lanes_data[0].get("avg_speed_kmh") or cap) < cap * 0.5:
        applied   = int(cap * CONGESTION_SPEED_REDUCTION)
        reason    = TriggerReason.flow_speed
        snapshot["avg_speed_kmh"] = lanes_data[0].get("avg_speed_kmh")
    else:
        applied   = cap
        reason    = TriggerReason.scheduled

    # Hard clamp: NEVER exceed official cap
    applied = min(applied, cap)
    snapshot["congestion_score"] = float(lanes_data[0].get("congestion") or 0) if lanes_data else 0

    decision = SpeedDecision(
        junction_id     = junction_id,
        decided_at      = datetime.now(timezone.utc),
        recommended_kmh = applied,
        applied_kmh     = applied,
        trigger_reason  = reason,
        factor_snapshot = snapshot,
    )
    db.add(decision)
    await db.flush()
    logger.info(f"Speed decision for {junction_id}: {applied} km/h ({reason})")
    return _decision_result(decision, "unilane")


# ── Helpers ───────────────────────────────────────────────

def _decision_result(obj, scenario_type: str) -> dict:
    base = {
        "junction_id":    str(obj.junction_id),
        "scenario_type":  scenario_type,
        "trigger_reason": str(obj.trigger_reason),
        "emergency_active": getattr(obj, "emergency_override", False),
        "factor_snapshot": obj.factor_snapshot,
        "computed_at":    obj.decided_at.isoformat(),
    }
    if scenario_type == "junction":
        base["signal_phase"]     = obj.phase
        base["green_duration_s"] = obj.green_duration_s
        base["cycle_duration_s"] = obj.factor_snapshot.get("cycle_duration_s")
    else:
        base["recommended_speed_kmh"] = obj.recommended_kmh
        base["applied_speed_kmh"]     = obj.applied_kmh
    return base

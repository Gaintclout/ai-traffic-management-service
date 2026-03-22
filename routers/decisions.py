"""
Router: /api/decisions
Trigger, retrieve, and manually override signal/speed decisions.
"""
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text
from typing import List

from core.database import get_db
from models.traffic import Junction, SignalDecision, SpeedDecision
from schemas.traffic import (
    SignalDecisionOut, SpeedDecisionOut,
    ManualOverrideRequest, DecisionResult,
)
from services.decision_engine import compute_signal_decision, compute_speed_decision

router = APIRouter(prefix="/api/decisions", tags=["Decisions"])


@router.post("/{junction_id}/compute", response_model=DecisionResult)
async def compute_decision(junction_id: str, db: AsyncSession = Depends(get_db)):
    """
    Trigger an immediate AI decision cycle for a junction.
    Automatically routes to signal or speed algorithm based on scenario_type.
    """
    j_result = await db.execute(select(Junction).where(Junction.id == junction_id))
    junction = j_result.scalar_one_or_none()
    if not junction:
        raise HTTPException(status_code=404, detail="Junction not found")

    if junction.scenario_type == "junction":
        result = await compute_signal_decision(db, junction_id)
    else:
        result = await compute_speed_decision(db, junction_id)

    return DecisionResult(**result, computed_at=datetime.now(timezone.utc))


@router.post("/{junction_id}/manual-override", response_model=SignalDecisionOut)
async def manual_override(
    junction_id: str,
    payload: ManualOverrideRequest,
    db: AsyncSession = Depends(get_db)
):
    """
    Operator forces a specific signal phase.
    Logged with operator_id for full audit trail.
    """
    j_result = await db.execute(select(Junction).where(Junction.id == junction_id))
    if not j_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Junction not found")

    decision = SignalDecision(
        junction_id         = junction_id,
        decided_at          = datetime.now(timezone.utc),
        phase               = payload.phase,
        green_duration_s    = payload.duration_s if payload.phase == "green" else None,
        trigger_reason      = "manual_override",
        emergency_override  = False,
        manual_operator_id  = payload.operator_id,
        factor_snapshot     = {"operator": payload.operator_id, "reason": payload.reason},
    )
    db.add(decision)
    await db.commit()
    await db.refresh(decision)
    return decision


@router.get("/{junction_id}/signals", response_model=List[SignalDecisionOut])
async def signal_history(
    junction_id: str,
    limit: int = 50,
    db: AsyncSession = Depends(get_db)
):
    """Recent signal decisions — used by audit log and Grafana panel."""
    result = await db.execute(
        select(SignalDecision)
        .where(SignalDecision.junction_id == junction_id)
        .order_by(SignalDecision.decided_at.desc())
        .limit(limit)
    )
    return result.scalars().all()


@router.get("/{junction_id}/speeds", response_model=List[SpeedDecisionOut])
async def speed_history(
    junction_id: str,
    limit: int = 50,
    db: AsyncSession = Depends(get_db)
):
    """Recent speed limit decisions for a unilane road."""
    result = await db.execute(
        select(SpeedDecision)
        .where(SpeedDecision.junction_id == junction_id)
        .order_by(SpeedDecision.decided_at.desc())
        .limit(limit)
    )
    return result.scalars().all()


@router.get("/{junction_id}/current-signal")
async def current_signal(junction_id: str, db: AsyncSession = Depends(get_db)):
    """Latest signal state — polled by the physical signal controller."""
    result = await db.execute(
        select(SignalDecision)
        .where(SignalDecision.junction_id == junction_id)
        .order_by(SignalDecision.decided_at.desc())
        .limit(1)
    )
    decision = result.scalar_one_or_none()
    if not decision:
        return {"phase": "red", "green_duration_s": None, "emergency": False, "as_of": None}
    return {
        "phase":            decision.phase,
        "green_duration_s": decision.green_duration_s,
        "emergency":        decision.emergency_override,
        "trigger":          decision.trigger_reason,
        "cycle_duration_s": (decision.factor_snapshot or {}).get("cycle_duration_s"),
        "lane_timings":     (decision.factor_snapshot or {}).get("lane_timings"),
        "factor_snapshot":  decision.factor_snapshot,
        "as_of":            decision.decided_at.isoformat(),
    }


@router.get("/{junction_id}/current-speed")
async def current_speed(junction_id: str, db: AsyncSession = Depends(get_db)):
    """Latest speed limit — polled by the variable speed board."""
    result = await db.execute(
        select(SpeedDecision)
        .where(SpeedDecision.junction_id == junction_id)
        .order_by(SpeedDecision.decided_at.desc())
        .limit(1)
    )
    decision = result.scalar_one_or_none()
    if not decision:
        return {"applied_kmh": None, "trigger": None, "as_of": None}
    return {
        "applied_kmh":      decision.applied_kmh,
        "recommended_kmh":  decision.recommended_kmh,
        "trigger":          decision.trigger_reason,
        "as_of":            decision.decided_at.isoformat(),
    }


@router.get("/{junction_id}/export-training-data")
async def export_training_data(junction_id: str, days: int = 30, db: AsyncSession = Depends(get_db)):
    """
    Export signal decisions + their factor snapshots for ML retraining.
    Emergency overrides excluded — only AI-generated decisions.
    """
    result = await db.execute(
        text("""
            SELECT
                decided_at,
                phase,
                green_duration_s,
                trigger_reason,
                factor_snapshot
            FROM signal_decisions
            WHERE junction_id = :jid
              AND emergency_override = FALSE
              AND manual_operator_id IS NULL
              AND decided_at >= NOW() - INTERVAL '1 day' * :days
            ORDER BY decided_at
        """),
        {"jid": junction_id, "days": days}
    )
    rows = result.fetchall()
    return [
        {
            "decided_at":      r[0].isoformat(),
            "phase":           r[1],
            "green_duration_s": r[2],
            "trigger_reason":  r[3],
            **r[4],  # flatten factor_snapshot fields
        }
        for r in rows
    ]

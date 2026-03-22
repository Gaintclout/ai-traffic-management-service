"""
Router: /api/incidents  &  /api/emergency
Incident reporting and emergency vehicle preemption.
"""
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List

from core.database import get_db
from models.traffic import Incident, EmergencyEvent, Junction
from schemas.traffic import (
    IncidentCreate, IncidentOut, IncidentResolve,
    EmergencyEventCreate, EmergencyEventOut,
)

# ── Incidents ─────────────────────────────────────────────
incidents_router = APIRouter(prefix="/api/incidents", tags=["Incidents"])


@incidents_router.post("/{junction_id}", response_model=IncidentOut, status_code=201)
async def report_incident(
    junction_id: str,
    payload: IncidentCreate,
    db: AsyncSession = Depends(get_db)
):
    """
    Report an incident (accident, encroachment, wrong-way, etc.).
    Once created, the decision engine will see this and adjust signal/speed.
    """
    j = await db.execute(select(Junction).where(Junction.id == junction_id))
    if not j.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Junction not found")

    incident = Incident(
        junction_id   = junction_id,
        detected_at   = datetime.now(timezone.utc),
        **payload.model_dump()
    )
    db.add(incident)
    await db.commit()
    await db.refresh(incident)
    return incident


@incidents_router.get("/{junction_id}", response_model=List[IncidentOut])
async def list_incidents(
    junction_id: str,
    active_only: bool = False,
    limit: int = 100,
    db: AsyncSession = Depends(get_db)
):
    q = select(Incident).where(Incident.junction_id == junction_id)
    if active_only:
        q = q.where(Incident.resolved == False)
    q = q.order_by(Incident.detected_at.desc()).limit(limit)
    result = await db.execute(q)
    return result.scalars().all()


@incidents_router.post("/{junction_id}/{incident_id}/resolve", response_model=IncidentOut)
async def resolve_incident(
    junction_id: str,
    incident_id: int,
    payload: IncidentResolve,
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Incident).where(
            Incident.id == incident_id,
            Incident.junction_id == junction_id,
            Incident.resolved == False,
        )
    )
    incident = result.scalar_one_or_none()
    if not incident:
        raise HTTPException(status_code=404, detail="Active incident not found")

    incident.resolved    = True
    incident.resolved_at = datetime.now(timezone.utc)
    incident.resolved_by = payload.operator_id
    if payload.notes:
        incident.description = (incident.description or "") + f"\nResolved: {payload.notes}"
    await db.commit()
    await db.refresh(incident)
    return incident


# ── Emergency Events ──────────────────────────────────────
emergency_router = APIRouter(prefix="/api/emergency", tags=["Emergency"])


@emergency_router.post("/{junction_id}", response_model=EmergencyEventOut, status_code=201)
async def report_emergency(
    junction_id: str,
    payload: EmergencyEventCreate,
    db: AsyncSession = Depends(get_db)
):
    """
    Register an emergency vehicle detection.
    The decision engine immediately switches to emergency override on next cycle.
    """
    j = await db.execute(select(Junction).where(Junction.id == junction_id))
    if not j.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Junction not found")

    event = EmergencyEvent(
        junction_id = junction_id,
        detected_at = datetime.now(timezone.utc),
        **payload.model_dump()
    )
    db.add(event)
    await db.commit()
    await db.refresh(event)
    return event


@emergency_router.get("/{junction_id}/active", response_model=List[EmergencyEventOut])
async def active_emergencies(junction_id: str, db: AsyncSession = Depends(get_db)):
    """Returns open emergency events (cleared_at IS NULL)."""
    result = await db.execute(
        select(EmergencyEvent).where(
            EmergencyEvent.junction_id == junction_id,
            EmergencyEvent.cleared_at == None,
        ).order_by(EmergencyEvent.detected_at.desc())
    )
    return result.scalars().all()


@emergency_router.post("/{junction_id}/{event_id}/clear", response_model=EmergencyEventOut)
async def clear_emergency(
    junction_id: str,
    event_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Mark emergency as cleared — resumes normal signal logic."""
    result = await db.execute(
        select(EmergencyEvent).where(
            EmergencyEvent.id == event_id,
            EmergencyEvent.junction_id == junction_id,
            EmergencyEvent.cleared_at == None,
        )
    )
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Open emergency event not found")

    event.cleared_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(event)
    return event
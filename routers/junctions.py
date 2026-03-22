"""
Router: /api/junctions
Junction registry — the enterprise plugin point.
POST here to onboard a new traffic site.
"""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text
from typing import List

from core.database import get_db
from models.traffic import Junction, RoadConfig, Camera
from schemas.traffic import (
    JunctionCreate, JunctionUpdate, JunctionOut,
    CameraCreate, CameraOut, RoadConfigOut,
)

router = APIRouter(prefix="/api/junctions", tags=["Junctions"])


@router.post("", response_model=JunctionOut, status_code=status.HTTP_201_CREATED)
async def create_junction(payload: JunctionCreate, db: AsyncSession = Depends(get_db)):
    """
    Register a new junction or road segment.
    Automatically creates its road_config record.
    """
    junction = Junction(
        name          = payload.name,
        scenario_type = payload.scenario_type,
        lat           = payload.lat,
        lng           = payload.lng,
        city          = payload.city,
        description   = payload.description,
    )
    db.add(junction)
    await db.flush()  # get junction.id before inserting road_config

    cfg_data = payload.road_config.model_dump()
    road_cfg = RoadConfig(junction_id=junction.id, **cfg_data)
    db.add(road_cfg)
    await db.commit()
    await db.refresh(junction)

    # Eager-load road_config for the response
    result = await db.execute(
        select(Junction).where(Junction.id == junction.id)
    )
    j = result.scalar_one()
    rc = await db.execute(select(RoadConfig).where(RoadConfig.junction_id == j.id))
    j.road_config = rc.scalar_one_or_none()
    return j


@router.get("", response_model=List[JunctionOut])
async def list_junctions(
    status: str = None,
    scenario_type: str = None,
    db: AsyncSession = Depends(get_db)
):
    """List all junctions. Filter by status or scenario_type."""
    q = select(Junction)
    if status:
        q = q.where(Junction.status == status)
    if scenario_type:
        q = q.where(Junction.scenario_type == scenario_type)
    result = await db.execute(q.order_by(Junction.created_at.desc()))
    return result.scalars().all()


@router.get("/{junction_id}", response_model=JunctionOut)
async def get_junction(junction_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Junction).where(Junction.id == junction_id))
    j = result.scalar_one_or_none()
    if not j:
        raise HTTPException(status_code=404, detail="Junction not found")
    return j


@router.patch("/{junction_id}", response_model=JunctionOut)
async def update_junction(
    junction_id: str,
    payload: JunctionUpdate,
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(Junction).where(Junction.id == junction_id))
    j = result.scalar_one_or_none()
    if not j:
        raise HTTPException(status_code=404, detail="Junction not found")
    for field, value in payload.model_dump(exclude_none=True).items():
        setattr(j, field, value)
    await db.commit()
    await db.refresh(j)
    return j


@router.delete("/{junction_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_junction(junction_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Junction).where(Junction.id == junction_id))
    j = result.scalar_one_or_none()
    if not j:
        raise HTTPException(status_code=404, detail="Junction not found")
    await db.delete(j)
    await db.commit()


# ── Cameras sub-resource ──────────────────────────────────

@router.post("/{junction_id}/cameras", response_model=CameraOut, status_code=status.HTTP_201_CREATED)
async def add_camera(
    junction_id: str,
    payload: CameraCreate,
    db: AsyncSession = Depends(get_db)
):
    """Add a camera to an existing junction."""
    j_result = await db.execute(select(Junction).where(Junction.id == junction_id))
    if not j_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Junction not found")

    camera = Camera(junction_id=junction_id, **payload.model_dump())
    db.add(camera)
    await db.commit()
    await db.refresh(camera)
    return camera


@router.get("/{junction_id}/cameras", response_model=List[CameraOut])
async def list_cameras(junction_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Camera).where(Camera.junction_id == junction_id)
    )
    return result.scalars().all()


@router.patch("/{junction_id}/cameras/{camera_id}/toggle", response_model=CameraOut)
async def toggle_camera(
    junction_id: str,
    camera_id: str,
    db: AsyncSession = Depends(get_db)
):
    """Enable or disable a specific camera."""
    result = await db.execute(
        select(Camera).where(Camera.id == camera_id, Camera.junction_id == junction_id)
    )
    cam = result.scalar_one_or_none()
    if not cam:
        raise HTTPException(status_code=404, detail="Camera not found")
    cam.active = not cam.active
    await db.commit()
    await db.refresh(cam)
    return cam


@router.get("/{junction_id}/road-config", response_model=RoadConfigOut)
async def get_road_config(junction_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(RoadConfig)
        .where(RoadConfig.junction_id == junction_id)
        .order_by(RoadConfig.effective_from.desc())
    )
    cfg = result.scalar_one_or_none()
    if not cfg:
        raise HTTPException(status_code=404, detail="Road config not found")
    return cfg
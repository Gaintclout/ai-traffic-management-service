"""
SQLAlchemy ORM models — mirrors the SQL schema in 002_tables.sql exactly.
All tables use UUID primary keys except the hypertables which use BIGSERIAL.
"""
import uuid
from datetime import datetime
from typing import Optional
from sqlalchemy import (
    Column, String, Boolean, Float, Integer, SmallInteger,
    Text, DateTime, ForeignKey, Numeric, BigInteger, JSON
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from core.database import Base


def _uuid():
    return str(uuid.uuid4())


# ── Enums (as string columns — PostgreSQL enums defined in migration) ──

class Junction(Base):
    __tablename__ = "junctions"

    id              = Column(UUID(as_uuid=False), primary_key=True, default=_uuid)
    name            = Column(Text, nullable=False)
    scenario_type   = Column(String(20), nullable=False)   # 'junction' | 'unilane'
    status          = Column(String(20), nullable=False, default="active")
    lat             = Column(Float)
    lng             = Column(Float)
    city            = Column(Text)
    description     = Column(Text)
    created_at      = Column(DateTime(timezone=True), default=datetime.utcnow)
    updated_at      = Column(DateTime(timezone=True), default=datetime.utcnow, onupdate=datetime.utcnow)

    cameras             = relationship("Camera", back_populates="junction", cascade="all, delete")
    road_config         = relationship("RoadConfig", back_populates="junction", uselist=False, cascade="all, delete")
    vehicle_counts      = relationship("VehicleCount", back_populates="junction", cascade="all, delete")
    signal_decisions    = relationship("SignalDecision", back_populates="junction", cascade="all, delete")
    speed_decisions     = relationship("SpeedDecision", back_populates="junction", cascade="all, delete")
    incidents           = relationship("Incident", back_populates="junction", cascade="all, delete")
    emergency_events    = relationship("EmergencyEvent", back_populates="junction", cascade="all, delete")


class RoadConfig(Base):
    __tablename__ = "road_config"

    id                      = Column(UUID(as_uuid=False), primary_key=True, default=_uuid)
    junction_id             = Column(UUID(as_uuid=False), ForeignKey("junctions.id", ondelete="CASCADE"), nullable=False)
    road_width_m            = Column(Numeric(5, 2), nullable=False)
    lanes                   = Column(SmallInteger, nullable=False, default=2)
    surface_type            = Column(String(20), nullable=False, default="asphalt")
    official_speed_cap_kmh  = Column(SmallInteger, nullable=False, default=60)
    pcu_weight_2w           = Column(Numeric(3, 2), nullable=False, default=0.50)
    pcu_weight_3w           = Column(Numeric(3, 2), nullable=False, default=0.75)
    pcu_weight_4w           = Column(Numeric(3, 2), nullable=False, default=1.00)
    pcu_weight_hv           = Column(Numeric(3, 2), nullable=False, default=2.50)
    extra                   = Column(JSONB)
    effective_from          = Column(DateTime(timezone=True), default=datetime.utcnow)
    updated_at              = Column(DateTime(timezone=True), default=datetime.utcnow, onupdate=datetime.utcnow)

    junction = relationship("Junction", back_populates="road_config")


class Camera(Base):
    __tablename__ = "cameras"

    id              = Column(UUID(as_uuid=False), primary_key=True, default=_uuid)
    junction_id     = Column(UUID(as_uuid=False), ForeignKey("junctions.id", ondelete="CASCADE"), nullable=False)
    rtsp_url        = Column(Text, nullable=False)
    lane_direction  = Column(String(20), nullable=False)
    position_label  = Column(Text)
    resolution      = Column(Text, default="1920x1080")
    fps             = Column(SmallInteger, default=25)
    active          = Column(Boolean, nullable=False, default=True)
    installed_at    = Column(DateTime(timezone=True))
    notes           = Column(Text)
    created_at      = Column(DateTime(timezone=True), default=datetime.utcnow)

    junction        = relationship("Junction", back_populates="cameras")
    vehicle_counts  = relationship("VehicleCount", back_populates="camera")
    incidents       = relationship("Incident", back_populates="camera")


class VehicleCount(Base):
    __tablename__ = "vehicle_counts"

    id               = Column(BigInteger, primary_key=True, autoincrement=True)
    junction_id      = Column(UUID(as_uuid=False), ForeignKey("junctions.id", ondelete="CASCADE"), nullable=False)
    camera_id        = Column(UUID(as_uuid=False), ForeignKey("cameras.id", ondelete="CASCADE"), nullable=False)
    bucket           = Column(DateTime(timezone=True), nullable=False)
    count_2w         = Column(SmallInteger, nullable=False, default=0)
    count_3w         = Column(SmallInteger, nullable=False, default=0)
    count_4w         = Column(SmallInteger, nullable=False, default=0)
    count_hv         = Column(SmallInteger, nullable=False, default=0)
    flow_speed_kmh   = Column(Numeric(5, 2))
    pcu_total        = Column(Numeric(7, 2))
    congestion_score = Column(Numeric(4, 3))

    junction = relationship("Junction", back_populates="vehicle_counts")
    camera   = relationship("Camera", back_populates="vehicle_counts")


class SignalDecision(Base):
    __tablename__ = "signal_decisions"

    id                  = Column(BigInteger, primary_key=True, autoincrement=True)
    junction_id         = Column(UUID(as_uuid=False), ForeignKey("junctions.id", ondelete="CASCADE"), nullable=False)
    decided_at          = Column(DateTime(timezone=True), default=datetime.utcnow)
    phase               = Column(String(10), nullable=False)         # green | yellow | red
    green_duration_s    = Column(SmallInteger)
    trigger_reason      = Column(String(30), nullable=False)
    emergency_override  = Column(Boolean, nullable=False, default=False)
    manual_operator_id  = Column(Text)
    factor_snapshot     = Column(JSONB, nullable=False, default=dict)

    junction = relationship("Junction", back_populates="signal_decisions")


class SpeedDecision(Base):
    __tablename__ = "speed_decisions"

    id               = Column(BigInteger, primary_key=True, autoincrement=True)
    junction_id      = Column(UUID(as_uuid=False), ForeignKey("junctions.id", ondelete="CASCADE"), nullable=False)
    decided_at       = Column(DateTime(timezone=True), default=datetime.utcnow)
    recommended_kmh  = Column(SmallInteger, nullable=False)
    applied_kmh      = Column(SmallInteger, nullable=False)
    trigger_reason   = Column(String(30), nullable=False)
    factor_snapshot  = Column(JSONB, nullable=False, default=dict)

    junction = relationship("Junction", back_populates="speed_decisions")


class Incident(Base):
    __tablename__ = "incidents"

    id            = Column(BigInteger, primary_key=True, autoincrement=True)
    junction_id   = Column(UUID(as_uuid=False), ForeignKey("junctions.id", ondelete="CASCADE"), nullable=False)
    camera_id     = Column(UUID(as_uuid=False), ForeignKey("cameras.id", ondelete="SET NULL"), nullable=True)
    detected_at   = Column(DateTime(timezone=True), default=datetime.utcnow)
    incident_type = Column(String(30), nullable=False)
    severity      = Column(String(20), nullable=False, default="medium")
    resolved      = Column(Boolean, nullable=False, default=False)
    resolved_at   = Column(DateTime(timezone=True))
    resolved_by   = Column(Text)
    description   = Column(Text)
    frame_ref     = Column(Text)
    meta          = Column(JSONB)

    junction = relationship("Junction", back_populates="incidents")
    camera   = relationship("Camera", back_populates="incidents")


class EmergencyEvent(Base):
    __tablename__ = "emergency_events"

    id                  = Column(BigInteger, primary_key=True, autoincrement=True)
    junction_id         = Column(UUID(as_uuid=False), ForeignKey("junctions.id", ondelete="CASCADE"), nullable=False)
    camera_id           = Column(UUID(as_uuid=False), ForeignKey("cameras.id", ondelete="SET NULL"), nullable=True)
    detected_at         = Column(DateTime(timezone=True), default=datetime.utcnow)
    vehicle_type        = Column(String(30), nullable=False)
    direction           = Column(String(20), nullable=False)
    preempt_duration_s  = Column(SmallInteger, nullable=False, default=60)
    cleared_at          = Column(DateTime(timezone=True))
    notes               = Column(Text)

    junction = relationship("Junction", back_populates="emergency_events")
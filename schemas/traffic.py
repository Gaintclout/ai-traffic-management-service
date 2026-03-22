"""
Pydantic v2 schemas — request bodies, response models, and internal DTOs.
"""
from __future__ import annotations
from datetime import datetime
from typing import Optional, List, Any
from pydantic import BaseModel, Field, field_validator
from enum import Enum


# ── Enums ─────────────────────────────────────────────────

class ScenarioType(str, Enum):
    junction = "junction"
    unilane  = "unilane"

class SiteStatus(str, Enum):
    active      = "active"
    inactive    = "inactive"
    maintenance = "maintenance"

class SignalPhase(str, Enum):
    green  = "green"
    yellow = "yellow"
    red    = "red"

class TriggerReason(str, Enum):
    scheduled       = "scheduled"
    vehicle_count   = "vehicle_count"
    bottleneck      = "bottleneck"
    encroachment    = "encroachment"
    emergency       = "emergency"
    accident        = "accident"
    manual_override = "manual_override"
    weather         = "weather"
    flow_speed      = "flow_speed"

class IncidentType(str, Enum):
    accident          = "accident"
    encroachment      = "encroachment"
    wrong_way         = "wrong_way"
    abandoned_vehicle = "abandoned_vehicle"
    road_debris       = "road_debris"
    fire              = "fire"
    other             = "other"

class SeverityLevel(str, Enum):
    low      = "low"
    medium   = "medium"
    high     = "high"
    critical = "critical"

class LaneDirection(str, Enum):
    north    = "north"
    south    = "south"
    east     = "east"
    west     = "west"
    inbound  = "inbound"
    outbound = "outbound"

class EmergencyVehicleType(str, Enum):
    ambulance  = "ambulance"
    fire_truck = "fire_truck"
    police     = "police"
    other      = "other"


# ── Road Config ───────────────────────────────────────────

class RoadConfigCreate(BaseModel):
    road_width_m:           float  = Field(..., gt=0, le=100, description="Road width in metres")
    lanes:                  int    = Field(2, ge=1, le=20)
    surface_type:           str    = "asphalt"
    official_speed_cap_kmh: int    = Field(60, ge=5, le=200, description="Statutory speed limit — AI will never exceed this")
    pcu_weight_2w:          float  = 0.50
    pcu_weight_3w:          float  = 0.75
    pcu_weight_4w:          float  = 1.00
    pcu_weight_hv:          float  = 2.50
    extra:                  Optional[dict] = None

class RoadConfigOut(RoadConfigCreate):
    id:             str
    junction_id:    str
    effective_from: datetime
    updated_at:     datetime
    model_config = {"from_attributes": True}


# ── Junction ──────────────────────────────────────────────

class JunctionCreate(BaseModel):
    name:          str          = Field(..., min_length=3, max_length=200)
    scenario_type: ScenarioType
    lat:           Optional[float] = Field(None, ge=-90, le=90)
    lng:           Optional[float] = Field(None, ge=-180, le=180)
    city:          Optional[str]   = None
    description:   Optional[str]  = None
    road_config:   RoadConfigCreate

class JunctionUpdate(BaseModel):
    name:        Optional[str]        = None
    status:      Optional[SiteStatus] = None
    city:        Optional[str]        = None
    description: Optional[str]        = None

class JunctionOut(BaseModel):
    id:            str
    name:          str
    scenario_type: str
    status:        str
    lat:           Optional[float]
    lng:           Optional[float]
    city:          Optional[str]
    description:   Optional[str]
    created_at:    datetime
    road_config:   Optional[RoadConfigOut] = None
    model_config   = {"from_attributes": True}


# ── Camera ────────────────────────────────────────────────

class CameraCreate(BaseModel):
    rtsp_url:       str           = Field(..., description="RTSP stream URL e.g. rtsp://host/stream")
    lane_direction: LaneDirection
    position_label: Optional[str] = None
    resolution:     str           = "1920x1080"
    fps:            int           = Field(25, ge=1, le=120)
    notes:          Optional[str] = None

    @field_validator("rtsp_url")
    @classmethod
    def must_be_rtsp(cls, v: str) -> str:
        if not (v.startswith("rtsp://") or v.startswith("rtmp://") or v.startswith("http")):
            raise ValueError("rtsp_url must be a valid stream URL (rtsp://, rtmp://, or http)")
        return v

class CameraOut(CameraCreate):
    id:           str
    junction_id:  str
    active:       bool
    created_at:   datetime
    model_config  = {"from_attributes": True}


# ── Vehicle Counts ────────────────────────────────────────

class VehicleCountCreate(BaseModel):
    camera_id:       str
    bucket:          datetime
    count_2w:        int   = Field(0, ge=0)
    count_3w:        int   = Field(0, ge=0)
    count_4w:        int   = Field(0, ge=0)
    count_hv:        int   = Field(0, ge=0)
    flow_speed_kmh:  Optional[float] = None
    pcu_total:       Optional[float] = None
    congestion_score: Optional[float] = Field(None, ge=0.0, le=1.0)

class VehicleCountOut(VehicleCountCreate):
    id:          int
    junction_id: str
    model_config = {"from_attributes": True}

class LanePCUSummary(BaseModel):
    lane_direction: str
    lane_pcu:       float
    avg_speed_kmh:  Optional[float]
    congestion:     Optional[float]


# ── Signal Decision ───────────────────────────────────────

class SignalDecisionCreate(BaseModel):
    phase:              SignalPhase
    green_duration_s:   Optional[int] = Field(None, ge=5, le=300)
    trigger_reason:     TriggerReason
    emergency_override: bool    = False
    factor_snapshot:    dict    = Field(default_factory=dict)

class ManualOverrideRequest(BaseModel):
    phase:           SignalPhase
    duration_s:      int   = Field(30, ge=5, le=300)
    operator_id:     str
    reason:          Optional[str] = None

class SignalDecisionOut(SignalDecisionCreate):
    id:          int
    junction_id: str
    decided_at:  datetime
    model_config = {"from_attributes": True}


# ── Speed Decision ────────────────────────────────────────

class SpeedDecisionOut(BaseModel):
    id:              int
    junction_id:     str
    decided_at:      datetime
    recommended_kmh: int
    applied_kmh:     int
    trigger_reason:  str
    factor_snapshot: dict
    model_config     = {"from_attributes": True}


# ── Incident ──────────────────────────────────────────────

class IncidentCreate(BaseModel):
    camera_id:     Optional[str]  = None
    incident_type: IncidentType
    severity:      SeverityLevel  = SeverityLevel.medium
    description:   Optional[str]  = None
    frame_ref:     Optional[str]  = None
    meta:          Optional[dict] = None

class IncidentResolve(BaseModel):
    operator_id: str
    notes:       Optional[str] = None

class IncidentOut(IncidentCreate):
    id:           int
    junction_id:  str
    detected_at:  datetime
    resolved:     bool
    resolved_at:  Optional[datetime]
    resolved_by:  Optional[str]
    model_config  = {"from_attributes": True}


# ── Emergency Events ──────────────────────────────────────

class EmergencyEventCreate(BaseModel):
    camera_id:         Optional[str]         = None
    vehicle_type:      EmergencyVehicleType
    direction:         LaneDirection
    preempt_duration_s: int                  = Field(60, ge=10, le=600)
    notes:             Optional[str]         = None

class EmergencyEventOut(EmergencyEventCreate):
    id:          int
    junction_id: str
    detected_at: datetime
    cleared_at:  Optional[datetime]
    model_config = {"from_attributes": True}


# ── ML Pipeline Schemas ───────────────────────────────────

class FrameAnalysisRequest(BaseModel):
    junction_id:  str
    camera_id:    str
    frame_base64: str = Field(..., description="Base64-encoded JPEG/PNG frame from camera")

class FrameAnalysisResult(BaseModel):
    camera_id:       str
    junction_id:     str
    count_2w:        int
    count_3w:        int
    count_4w:        int
    count_hv:        int
    flow_speed_kmh:  Optional[float]
    pcu_total:       float
    congestion_score: float
    detections:      List[dict]     # raw YOLO bounding boxes
    processed_at:    datetime

class DecisionRequest(BaseModel):
    junction_id: str

class DecisionResult(BaseModel):
    junction_id:    str
    scenario_type:  str
    # Junction scenario
    signal_phase:        Optional[str]   = None
    green_duration_s:    Optional[int]   = None
    cycle_duration_s:    Optional[int]   = None
    # Unilane scenario
    recommended_speed_kmh: Optional[int] = None
    applied_speed_kmh:     Optional[int] = None
    # Common
    trigger_reason:   str
    emergency_active: bool
    factor_snapshot:  dict
    computed_at:      datetime


# ── Analytics & Dashboard ─────────────────────────────────

class TrendPoint(BaseModel):
    minute:        datetime
    total_pcu:     Optional[float]
    avg_speed_kmh: Optional[float]
    max_congestion: Optional[float]

class VehicleBreakdown(BaseModel):
    hour:    datetime
    tw:      int
    three_w: int
    four_w:  int
    hv:      int
    pcu:     float

class HealthCheck(BaseModel):
    status:      str
    db_ok:       bool
    ml_ready:    bool
    active_sites: int
    version:     str = "1.0.0"

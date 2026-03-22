"""
ML Pipeline — Vehicle Detection & Flow Estimation
==================================================
Uses:
  • YOLOv8 (ultralytics, free open weights)   — vehicle detection + classification
  • OpenCV Farneback optical flow              — speed estimation (no extra model needed)
  • Rule-based PCU weighting                  — configurable per road_config

No paid API, no cloud service, runs on CPU (slow but functional for POC).
Set ML_DEVICE=cuda in .env to use GPU.
"""
import base64
import time
import numpy as np
from datetime import datetime
from typing import Optional
import structlog

logger = structlog.get_logger()

# ── Vehicle class mapping for YOLOv8 COCO labels ─────────
# COCO classes relevant to traffic:
#   1=bicycle, 2=car, 3=motorcycle, 5=bus, 7=truck
#   We map these to our 4-tier classification.
YOLO_CLASS_MAP = {
    1:  "2w",   # bicycle
    2:  "4w",   # car
    3:  "2w",   # motorcycle
    5:  "hv",   # bus
    6:  "hv",   # train (edge case)
    7:  "hv",   # truck
    # 3-wheelers not in COCO — we infer from bounding box aspect ratio
}

# Bounding box aspect ratio heuristic for 3-wheelers (auto-rickshaw)
THREE_WHEELER_ASPECT_MIN = 0.55
THREE_WHEELER_ASPECT_MAX = 0.90
THREE_WHEELER_AREA_MAX   = 8000   # pixels squared (smaller than a car)


class VehicleDetector:
    """
    Wraps YOLOv8 for vehicle detection.
    Model is downloaded automatically on first use (~6 MB for nano).
    """

    def __init__(self, model_path: str = "yolov8n.pt", device: str = "cpu", conf: float = 0.45):
        self.model_path = model_path
        self.device     = device
        self.conf       = conf
        self._model     = None
        self._ready     = False

    def load(self) -> None:
        """Lazy-load the model. Called once at startup."""
        try:
            from ultralytics import YOLO
            logger.info(f"Loading YOLOv8 model: {self.model_path} on {self.device}")
            self._model = YOLO(self.model_path)
            self._model.to(self.device)
            self._ready = True
            logger.info("YOLOv8 model loaded successfully")
        except Exception as e:
            logger.error(f"Failed to load YOLOv8: {e}. ML pipeline will return zeros.")
            self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready

    def detect(self, frame: np.ndarray) -> dict:
        """
        Run inference on a single frame.
        Returns counts per vehicle class + raw detections.
        """
        if not self._ready:
            return self._zero_result()

        results   = self._model(frame, conf=self.conf, verbose=False)
        detections = []
        counts = {"2w": 0, "3w": 0, "4w": 0, "hv": 0}

        for r in results:
            for box in r.boxes:
                cls_id    = int(box.cls[0])
                conf_val  = float(box.conf[0])
                x1, y1, x2, y2 = map(int, box.xyxy[0])
                w, h = x2 - x1, y2 - y1
                area = w * h

                # Map COCO class → our tier
                tier = YOLO_CLASS_MAP.get(cls_id)
                if tier is None:
                    continue  # not a vehicle class

                # Heuristic: could this be a 3-wheeler?
                if tier == "4w":
                    aspect = w / h if h > 0 else 1.0
                    if (THREE_WHEELER_ASPECT_MIN <= aspect <= THREE_WHEELER_ASPECT_MAX
                            and area < THREE_WHEELER_AREA_MAX):
                        tier = "3w"

                counts[tier] += 1
                detections.append({
                    "class":  tier,
                    "conf":   round(conf_val, 3),
                    "bbox":   [x1, y1, x2, y2],
                    "area":   area,
                })

        return {"counts": counts, "detections": detections}

    def _zero_result(self) -> dict:
        return {"counts": {"2w": 0, "3w": 0, "4w": 0, "hv": 0}, "detections": []}


class OpticalFlowEstimator:
    """
    Estimates vehicle speed using Farneback dense optical flow.
    Requires two consecutive frames. Returns speed in km/h (approximate).

    Calibration: pixels_per_meter should be set per camera based on
    known road width and camera mounting height. Default works for POC.
    """

    def __init__(self, pixels_per_meter: float = 8.0, fps: float = 25.0):
        self.pixels_per_meter = pixels_per_meter
        self.fps              = fps
        self._prev_gray: Optional[np.ndarray] = None

    def update(self, frame: np.ndarray) -> Optional[float]:
        """
        Feed a new frame. Returns speed estimate in km/h,
        or None if this is the first frame (no previous to compare).
        """
        import cv2
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        if self._prev_gray is None:
            self._prev_gray = gray
            return None

        flow = cv2.calcOpticalFlowFarneback(
            self._prev_gray, gray,
            None,
            pyr_scale=0.5, levels=3, winsize=15,
            iterations=3, poly_n=5, poly_sigma=1.2,
            flags=0
        )
        self._prev_gray = gray

        # Magnitude of flow vectors → pixels/frame → m/s → km/h
        magnitude = np.sqrt(flow[..., 0]**2 + flow[..., 1]**2)
        # Take 90th percentile to focus on moving vehicles, not noise
        pct90     = float(np.percentile(magnitude, 90))
        speed_mps = (pct90 / self.pixels_per_meter) * self.fps
        speed_kmh = speed_mps * 3.6
        return round(min(speed_kmh, 200.0), 2)   # cap at 200 km/h


class PCUCalculator:
    """
    Computes Passenger Car Unit equivalent from vehicle counts.
    Weights come from road_config so each site can be calibrated.
    """

    def __init__(self, w2w: float = 0.5, w3w: float = 0.75, w4w: float = 1.0, whv: float = 2.5):
        self.w2w = w2w
        self.w3w = w3w
        self.w4w = w4w
        self.whv = whv

    def compute(self, count_2w: int, count_3w: int, count_4w: int, count_hv: int) -> float:
        return round(
            count_2w * self.w2w +
            count_3w * self.w3w +
            count_4w * self.w4w +
            count_hv * self.whv,
            2
        )

    def congestion_score(self, pcu_total: float, road_capacity_pcu: float = 60.0) -> float:
        """
        Normalised congestion: 0.0 = free flow, 1.0 = gridlock.
        road_capacity_pcu is a typical 10-second window capacity.
        """
        return round(min(pcu_total / road_capacity_pcu, 1.0), 3)


class AnomalyDetector:
    """
    Rule-based anomaly detection on top of YOLO detections.
    Returns flags for: accident, encroachment, wrong-way.
    In a full system this would use a separate trained classifier.
    """

    @staticmethod
    def detect_encroachment(detections: list, frame_width: int, lane_boundary_x: float = 0.5) -> bool:
        """
        Flags encroachment if a vehicle bounding box centroid crosses
        the lane boundary (approximate — frame_width * boundary fraction).
        """
        boundary = int(frame_width * lane_boundary_x)
        for d in detections:
            cx = (d["bbox"][0] + d["bbox"][2]) // 2
            if cx > boundary and d["class"] in ("hv", "4w"):
                return True
        return False

    @staticmethod
    def detect_stopped_vehicles(
        prev_detections: list,
        curr_detections: list,
        flow_speed_kmh: Optional[float],
    ) -> bool:
        """
        Heuristic: many vehicles + near-zero flow speed = possible accident.
        """
        total_vehicles = sum(
            1 for d in curr_detections if d["class"] in ("4w", "hv")
        )
        return total_vehicles >= 3 and flow_speed_kmh is not None and flow_speed_kmh < 2.0


def decode_frame(frame_base64: str) -> np.ndarray:
    """Decode a base64 JPEG/PNG into a BGR numpy array for OpenCV."""
    import cv2
    data   = base64.b64decode(frame_base64)
    arr    = np.frombuffer(data, dtype=np.uint8)
    frame  = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError("Could not decode frame — invalid image data")
    return frame


# ── Singleton instances (loaded once at startup) ─────────

_detector = None
_anomaly  = AnomalyDetector()


def get_detector() -> VehicleDetector:
    global _detector
    if _detector is None:
        from core.config import settings
        _detector = VehicleDetector(
            model_path=settings.YOLO_MODEL_PATH,
            device=settings.ML_DEVICE,
            conf=settings.ML_CONFIDENCE_THRESHOLD,
        )
    return _detector


def get_anomaly_detector() -> AnomalyDetector:
    return _anomaly
"""
Lane scoring model for junction signal decisions.

This module supports two modes:
1. If a trained model artifact exists, load and use it.
2. Otherwise fall back to a deterministic heuristic scorer that still combines
   all available factors into one ML-style score.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import structlog

from core.config import settings

logger = structlog.get_logger()

FEATURE_ORDER = [
    "queue_pcu",
    "wait_seconds",
    "avg_speed_kmh",
    "congestion",
    "is_bottleneck",
    "weather_risk",
    "incident_pressure",
]


class LaneDecisionModel:
    def __init__(self, model_path: str):
        self.model_path = model_path
        self._model = None
        self._loaded = False

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True

        path = Path(self.model_path)
        if not path.exists():
            logger.info("No trained decision model artifact found; using heuristic scorer")
            return

        try:
            import joblib  # optional dependency

            self._model = joblib.load(path)
            logger.info(f"Loaded decision model from {path}")
        except Exception as e:
            logger.warning(f"Failed to load decision model from {path}: {e}; using heuristic scorer")
            self._model = None

    @property
    def ready(self) -> bool:
        return self._model is not None

    def score_lane(self, features: dict) -> float:
        self.load()
        if self._model is not None:
            vector = [[float(features.get(name, 0.0)) for name in FEATURE_ORDER]]
            try:
                if hasattr(self._model, "predict_proba"):
                    return float(self._model.predict_proba(vector)[0][1])
                pred = self._model.predict(vector)[0]
                return float(pred)
            except Exception as e:
                logger.warning(f"Decision model inference failed: {e}; falling back to heuristic scorer")

        return self._heuristic_score(features)

    @staticmethod
    def _heuristic_score(features: dict) -> float:
        queue_score = min(float(features.get("queue_pcu", 0.0)) / 120.0, 1.0)
        wait_score = min(float(features.get("wait_seconds", 0.0)) / 300.0, 1.0)
        speed_score = 1.0 - min(float(features.get("avg_speed_kmh", 0.0)) / 60.0, 1.0)
        congestion_score = min(float(features.get("congestion", 0.0)), 1.0)
        bottleneck_score = 1.0 if float(features.get("is_bottleneck", 0.0)) >= 1.0 else 0.0
        weather_score = min(float(features.get("weather_risk", 0.0)), 1.0)
        incident_score = min(float(features.get("incident_pressure", 0.0)), 1.0)

        return round(
            0.34 * queue_score +
            0.24 * wait_score +
            0.14 * congestion_score +
            0.10 * speed_score +
            0.08 * bottleneck_score +
            0.05 * weather_score +
            0.05 * incident_score,
            4,
        )


_decision_model: Optional[LaneDecisionModel] = None


def get_decision_model() -> LaneDecisionModel:
    global _decision_model
    if _decision_model is None:
        _decision_model = LaneDecisionModel(settings.ML_DECISION_MODEL_PATH)
    return _decision_model

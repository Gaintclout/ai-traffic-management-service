from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # App
    APP_ENV: str = "development"
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    APP_DEBUG: bool = True
    SECRET_KEY: str = "dev-secret-change-me"

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://traffic_user:traffic_pass@localhost:5432/traffic_db"
    DATABASE_SYNC_URL: str = "postgresql://traffic_user:traffic_pass@localhost:5432/traffic_db"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20

    # ML
    YOLO_MODEL_PATH: str = "yolov8n.pt"
    ML_CONFIDENCE_THRESHOLD: float = 0.45
    ML_DEVICE: str = "cpu"
    ML_USE_DECISION_MODEL: bool = True
    ML_DECISION_MODEL_PATH: str = "artifacts/decision_model.joblib"

    # Celery
    REDIS_URL: str = "redis://localhost:6379/0"

    # Free external APIs
    WEATHER_API_URL: str = "https://api.open-meteo.com/v1/forecast"
    NOMINATIM_URL: str = "https://nominatim.openstreetmap.org"

    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()

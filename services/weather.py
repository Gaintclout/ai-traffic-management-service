"""
Free weather integration using Open-Meteo API.
No API key, no credit card — completely free.
Used to adjust speed limits based on rain/fog/visibility.
"""
import httpx
from typing import Optional
from core.config import settings
import structlog

logger = structlog.get_logger()


class WeatherService:
    """
    Fetches current weather conditions for a GPS coordinate.
    Returns weather_code and visibility that the decision engine uses
    to reduce speed limits in adverse conditions.

    WMO weather codes:
    0     = clear sky
    1-3   = mainly clear / partly cloudy
    45,48 = fog
    51-67 = drizzle / rain
    71-77 = snow
    80-82 = showers
    95-99 = thunderstorm
    """

    SPEED_REDUCTION_BY_CODE = {
        "fog":         0.50,
        "heavy_rain":  0.60,
        "rain":        0.75,
        "clear":       1.00,
    }

    async def get_conditions(self, lat: float, lng: float) -> dict:
        """Returns current weather conditions. Falls back gracefully on error."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    settings.WEATHER_API_URL,
                    params={
                        "latitude":  lat,
                        "longitude": lng,
                        "current":   "weather_code,visibility,wind_speed_10m,precipitation",
                        "forecast_days": 1,
                    }
                )
                resp.raise_for_status()
                data    = resp.json()
                current = data.get("current", {})
                return {
                    "weather_code":   current.get("weather_code", 0),
                    "visibility_m":   current.get("visibility", 10000),
                    "wind_speed_kmh": current.get("wind_speed_10m", 0),
                    "precipitation":  current.get("precipitation", 0),
                    "category":       self._categorise(current.get("weather_code", 0)),
                    "speed_factor":   self._speed_factor(current.get("weather_code", 0)),
                }
        except Exception as e:
            logger.warning(f"Weather API unavailable: {e} — assuming clear conditions")
            return {
                "weather_code": 0, "visibility_m": 10000,
                "wind_speed_kmh": 0, "precipitation": 0,
                "category": "clear", "speed_factor": 1.0,
            }

    def _categorise(self, code: int) -> str:
        if code in (45, 48):
            return "fog"
        if code in (63, 65, 66, 67, 82):
            return "heavy_rain"
        if 51 <= code <= 81:
            return "rain"
        if 71 <= code <= 77:
            return "snow"
        return "clear"

    def _speed_factor(self, code: int) -> float:
        cat = self._categorise(code)
        return self.SPEED_REDUCTION_BY_CODE.get(cat, 1.0)


weather_service = WeatherService()
"""Historical weather from Open-Meteo."""

from datetime import datetime, timedelta, timezone

import httpx

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"  # recent ~3 months
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
HOURLY = "temperature_2m,apparent_temperature,relative_humidity_2m,dew_point_2m,wind_speed_10m,precipitation"


def fetch_weather(
    lat: float, lon: float, start_gmt: datetime, duration_s: float, client: httpx.Client | None = None
) -> dict | None:
    """Conditions at the hour nearest the run's midpoint, or None on failure."""
    mid = start_gmt + timedelta(seconds=duration_s / 2)
    day = mid.date().isoformat()
    recent = datetime.now(timezone.utc) - mid < timedelta(days=80)
    params = {
        "latitude": round(lat, 3),
        "longitude": round(lon, 3),
        "start_date": day,
        "end_date": day,
        "hourly": HOURLY,
        "timezone": "GMT",
    }
    try:
        http = client or httpx.Client(timeout=10)
        resp = http.get(FORECAST_URL if recent else ARCHIVE_URL, params=params)
        resp.raise_for_status()
        hourly = resp.json()["hourly"]
    except (httpx.HTTPError, KeyError, ValueError):
        return None
    hour = min(mid.hour + (1 if mid.minute >= 30 else 0), 23)

    def pick(key: str):
        return hourly.get(key, [None] * 24)[hour]

    return {
        "source": "open-meteo",
        "time_utc": f"{day}T{hour:02d}:00",
        "temperature_c": pick("temperature_2m"),
        "feels_like_c": pick("apparent_temperature"),
        "humidity_pct": pick("relative_humidity_2m"),
        "dew_point_c": pick("dew_point_2m"),
        "wind_kmh": pick("wind_speed_10m"),
        "precipitation_mm": pick("precipitation"),
    }

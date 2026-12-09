"""Live weather forecasts from Open-Meteo.

The free API is for non-commercial use only (fewer than 10,000 calls/day).
For commercial use, set `weather.open_meteo_api_key`; calls then go to the
customer endpoint. Data is CC BY 4.0: attribute Open-Meteo.
"""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import requests

FREE = "https://api.open-meteo.com/v1/forecast"
PAID = "https://customer-api.open-meteo.com/v1/forecast"
BATCH = 50  # locations per request


def summarize(hourly_times: list[str], gusts: list, rain: list) -> dict:
    g = np.array([np.nan if v is None else v for v in gusts], dtype=float)
    p = np.array([0.0 if v is None else v for v in rain], dtype=float)
    roll = np.convolve(p, np.ones(24), mode="valid") if len(p) >= 24 else np.array([p.sum()])
    return {
        "max_gust_kmh": float(np.nanmax(g)) if np.isfinite(g).any() else 0.0,
        "max_rain_24h_mm": float(roll.max()) if roll.size else 0.0,
        "valid_from": hourly_times[0] if hourly_times else None,
        "valid_to": hourly_times[-1] if hourly_times else None,
    }


def fetch_forecast(cfg: dict, points: list[tuple[float, float]], when: datetime | None = None) -> list[dict]:
    w = cfg["weather"]
    key = w.get("open_meteo_api_key")
    url = PAID if key else FREE
    out: list[dict] = []
    for i in range(0, len(points), BATCH):
        chunk = points[i:i + BATCH]
        params = {
            "latitude": ",".join(f"{lat:.4f}" for _, lat in chunk),
            "longitude": ",".join(f"{lon:.4f}" for lon, _ in chunk),
            "hourly": "wind_gusts_10m,precipitation",
            "forecast_hours": int(w["horizon_hours"]),
            "wind_speed_unit": "kmh",
            "timezone": "UTC",
        }
        if key:
            params["apikey"] = key
        r = requests.get(url, params=params, timeout=60, headers={"User-Agent": "vegrisk-mvp/0.1"})
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict):
            data = [data]
        for (lon, lat), d in zip(chunk, data):
            hr = d.get("hourly", {})
            s = summarize(hr.get("time", []), hr.get("wind_gusts_10m", []), hr.get("precipitation", []))
            out.append({"lon": lon, "lat": lat, **s})
    return out


def now_utc() -> datetime:
    return datetime.now(timezone.utc)

"""Region configuration: YAML files merged over built-in defaults.

Everything region-specific (buffers, weights, thresholds, currency) lives in
config, so a hilly forest region and a flat urban one can be tuned without
code changes (spec 1.2 principle 4).
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("VEGRISK_CONFIG_DIR", ROOT / "config" / "regions"))
DATA_DIR = Path(os.environ.get("VEGRISK_DATA_DIR", ROOT / "data"))

DEFAULTS: dict[str, Any] = {
    "mode": "demo",
    "country": "IN",
    "currency": "INR",
    "units": "metric",
    "network": {
        "segment_length_m": 100,
        "merge_tail_under_m": 30,
        "min_line_length_m": 20,
        "snap_tolerance_m": 5,
        "fall_in_extra_m": 15,
        "corridor_half_width_m": {"distribution": 7.5, "sub_transmission": 15, "transmission": 25},
    },
    "scan": {
        "window_days": 30,
        "fallback_window_days": 60,
        "max_cloud_pct": 40,
        "min_scenes": 3,
        "dense_ndvi": 0.5,
        "low_confidence_valid_pct": 30,
        "degraded_low_conf_share": 0.20,
    },
    "scoring": {
        "version": "rules-v1",
        "weights": {"height": 0.35, "density": 0.25, "growth": 0.20, "time_since_trim": 0.10, "criticality": 0.10},
        "clearance_height_m": {"distribution": 8, "sub_transmission": 12, "transmission": 15},
        "growth_cap_ndvi": 0.2,
        "trim_cycle_months": 24,
        "unknown_trim_value": 0.5,
        "criticality": {"distribution": 0.4, "sub_transmission": 0.7, "transmission": 1.0},
        "fire_zone_bonus": 0.2,
        "bands": {"medium": 40, "high": 70, "critical": 85},
    },
    "work_orders": {
        "group_gap_m": 300,
        "productivity_m2_per_crew_hour": 120,
        "crew_rate_per_hour": 1800,
        "verify_density_drop": 0.25,
    },
    "weather": {
        "provider": "demo",
        "open_meteo_api_key": None,
        "horizon_hours": 72,
        "gust_kmh": 50,
        "rain_mm_24h": 64.5,
        "dedupe_hours": 24,
    },
    "sources": {
        "stac_url": "https://earth-search.aws.element84.com/v1",
        "stac_collection": "sentinel-2-c1-l2a",
        "overpass_url": "https://overpass-api.de/api/interpreter",
        "canopy_tiles_index": "https://dataforgood-fb-data.s3.amazonaws.com/forests/v1/alsgedi_global_v6_float/tiles.geojson",
        "canopy_tiles_base": "https://dataforgood-fb-data.s3.amazonaws.com/forests/v1/alsgedi_global_v6_float/chm",
        "canopy_resolution_m": 2,
    },
    "notifications": {"email_to": [], "smtp": None},
    "fire_zones": [],
}


def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def validate(cfg: dict) -> dict:
    """Light validation so a bad config fails loudly at load time."""
    for key in ("id", "name", "bbox"):
        if key not in cfg:
            raise ValueError(f"region config missing '{key}'")
    bbox = cfg["bbox"]
    if len(bbox) != 4 or not (bbox[0] < bbox[2] and bbox[1] < bbox[3]):
        raise ValueError("bbox must be [lon_min, lat_min, lon_max, lat_max]")
    w = cfg["scoring"]["weights"]
    total = sum(w.values())
    if abs(total - 1.0) > 1e-6:
        raise ValueError(f"scoring weights must sum to 1.0 (got {total:.3f})")
    b = cfg["scoring"]["bands"]
    if not (0 < b["medium"] < b["high"] < b["critical"] <= 100):
        raise ValueError("bands must satisfy 0 < medium < high < critical <= 100")
    if cfg["mode"] not in ("demo", "live"):
        raise ValueError("mode must be 'demo' or 'live'")
    return cfg


def load_region_config(region_id: str, config_dir: Path | None = None) -> dict:
    d = Path(config_dir or CONFIG_DIR)
    path = d / f"{region_id}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"no config for region '{region_id}' at {path}")
    raw = yaml.safe_load(path.read_text()) or {}
    cfg = deep_merge(DEFAULTS, raw)
    # Settings changed in the Admin screen are stored next to the region's data.
    ov = DATA_DIR / region_id / "config_overrides.json"
    if ov.exists():
        import json
        cfg = deep_merge(cfg, json.loads(ov.read_text()))
    return validate(cfg)


EDITABLE = {
    "scoring": ("weights", "clearance_height_m", "growth_cap_ndvi", "trim_cycle_months", "unknown_trim_value",
                "criticality", "fire_zone_bonus", "bands"),
    "scan": ("window_days", "max_cloud_pct", "dense_ndvi", "low_confidence_valid_pct"),
    "work_orders": ("group_gap_m", "productivity_m2_per_crew_hour", "crew_rate_per_hour", "verify_density_drop"),
    "weather": ("gust_kmh", "rain_mm_24h", "dedupe_hours", "horizon_hours"),
}


def save_overrides(region_id: str, changes: dict) -> dict:
    """Merge admin edits into the region's override file after validating the result."""
    import json
    for section, keys in changes.items():
        if section not in EDITABLE:
            raise ValueError(f"'{section}' is not editable")
        for k in keys:
            if k not in EDITABLE[section]:
                raise ValueError(f"'{section}.{k}' is not editable")
    path = DATA_DIR / region_id / "config_overrides.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    current = json.loads(path.read_text()) if path.exists() else {}
    merged = deep_merge(current, changes)
    # Validate the full config with the changes before saving.
    base = yaml.safe_load((CONFIG_DIR / f"{region_id}.yaml").read_text()) or {}
    validate(deep_merge(deep_merge(DEFAULTS, base), merged))
    path.write_text(json.dumps(merged, indent=2))
    return merged


def list_region_configs(config_dir: Path | None = None) -> list[str]:
    d = Path(config_dir or CONFIG_DIR)
    return sorted(p.stem for p in d.glob("*.yaml"))


def voltage_class(voltage_kv: float | None) -> str:
    """Map a voltage to the class used for buffers, clearance and criticality."""
    if voltage_kv is None:
        return "distribution"
    if voltage_kv >= 220:
        return "transmission"
    if voltage_kv >= 66:
        return "sub_transmission"
    return "distribution"


def region_data_dir(region_id: str) -> Path:
    p = DATA_DIR / region_id
    p.mkdir(parents=True, exist_ok=True)
    return p

"""Region registry: keeps the regions table in sync with the YAML configs."""
from __future__ import annotations

import json

from .config import load_region_config
from .db import now_iso, one
from .geo import region_epsg


def ensure_region(con, region_id: str) -> dict:
    cfg = load_region_config(region_id)
    epsg = region_epsg(cfg["bbox"])
    existing = one(con, "SELECT id FROM regions WHERE id=?", (region_id,))
    if existing:
        con.execute("UPDATE regions SET name=?, crs_epsg=?, bbox_json=?, config_json=? WHERE id=?",
                    (cfg["name"], epsg, json.dumps(cfg["bbox"]), json.dumps(cfg), region_id))
    else:
        con.execute("INSERT INTO regions(id, name, crs_epsg, bbox_json, config_json, created_at) VALUES (?,?,?,?,?,?)",
                    (region_id, cfg["name"], epsg, json.dumps(cfg["bbox"]), json.dumps(cfg), now_iso()))
    con.commit()
    cfg["_epsg"] = epsg
    return cfg


def get_region_cfg(con, region_id: str) -> dict:
    r = one(con, "SELECT * FROM regions WHERE id=?", (region_id,))
    if not r:
        return ensure_region(con, region_id)
    cfg = json.loads(r["config_json"])
    cfg["_epsg"] = r["crs_epsg"]
    return cfg

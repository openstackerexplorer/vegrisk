"""Storage layer.

The MVP uses SQLite (zero setup) with the same tables as spec section 4.4.
Geometry is stored twice: as WKB in the region's metric UTM CRS for analysis,
and as GeoJSON in WGS84 plus a bbox for fast map queries. Moving to PostGIS
means replacing this module's connection + bbox queries; callers only use the
helpers below.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import DATA_DIR

DB_PATH = Path(os.environ.get("VEGRISK_DB", DATA_DIR / "vegrisk.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS regions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    crs_epsg INTEGER NOT NULL,
    bbox_json TEXT NOT NULL,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    region_id TEXT NOT NULL REFERENCES regions(id) ON DELETE CASCADE,
    source TEXT NOT NULL,              -- osm | customer | demo
    ext_id TEXT,
    voltage_kv REAL,
    vclass TEXT NOT NULL,
    feeder_id TEXT,
    name TEXT,
    geom_utm BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_lines_region ON lines(region_id);

CREATE TABLE IF NOT EXISTS segments (
    segment_id TEXT PRIMARY KEY,
    region_id TEXT NOT NULL REFERENCES regions(id) ON DELETE CASCADE,
    line_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    length_m REAL NOT NULL,
    vclass TEXT NOT NULL,
    voltage_kv REAL,
    feeder_id TEXT,
    in_fire_zone INTEGER NOT NULL DEFAULT 0,
    geom_utm BLOB NOT NULL,
    geojson TEXT NOT NULL,
    minx REAL, miny REAL, maxx REAL, maxy REAL,
    cx REAL, cy REAL
);
CREATE INDEX IF NOT EXISTS ix_segments_region ON segments(region_id);
CREATE INDEX IF NOT EXISTS ix_segments_bbox ON segments(region_id, minx, maxx, miny, maxy);
CREATE INDEX IF NOT EXISTS ix_segments_feeder ON segments(region_id, feeder_id);

CREATE TABLE IF NOT EXISTS corridors (
    segment_id TEXT NOT NULL REFERENCES segments(segment_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                -- core | fall_in
    width_m REAL NOT NULL,
    area_m2 REAL NOT NULL,
    geom_utm BLOB NOT NULL,
    PRIMARY KEY (segment_id, kind)
);

CREATE TABLE IF NOT EXISTS segment_static (
    segment_id TEXT PRIMARY KEY REFERENCES segments(segment_id) ON DELETE CASCADE,
    h_p90 REAL, h_max REAL, h_source TEXT, computed_at TEXT
);

CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    region_id TEXT NOT NULL REFERENCES regions(id) ON DELETE CASCADE,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    scene_count INTEGER,
    cloud_pct REAL,
    ndvi_path TEXT,
    rgb_path TEXT,
    status TEXT NOT NULL,              -- running | complete | degraded | failed
    low_conf_share REAL,
    started_at TEXT, finished_at TEXT, runtime_s REAL, error TEXT
);
CREATE INDEX IF NOT EXISTS ix_scans_region ON scans(region_id, window_end);

CREATE TABLE IF NOT EXISTS segment_metrics (
    scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
    segment_id TEXT NOT NULL,
    ndvi_mean REAL, dense_pct REAL, valid_pct REAL,
    h_p90 REAL, h_max REAL,
    d_ndvi_prev REAL, d_ndvi_yoy REAL,
    PRIMARY KEY (scan_id, segment_id)
);
CREATE INDEX IF NOT EXISTS ix_metrics_segment ON segment_metrics(segment_id, scan_id);

CREATE TABLE IF NOT EXISTS segment_risk (
    scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
    segment_id TEXT NOT NULL,
    scoring_version TEXT NOT NULL,
    score REAL NOT NULL,
    band TEXT NOT NULL,
    f_height REAL, f_density REAL, f_growth REAL, f_time REAL, f_crit REAL,
    confidence TEXT NOT NULL,          -- ok | low
    override_band TEXT, override_reason TEXT, override_by TEXT, override_at TEXT,
    PRIMARY KEY (scan_id, segment_id)
);
CREATE INDEX IF NOT EXISTS ix_risk_band ON segment_risk(scan_id, band);
CREATE INDEX IF NOT EXISTS ix_risk_segment ON segment_risk(segment_id, scan_id);

CREATE TABLE IF NOT EXISTS work_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    region_id TEXT NOT NULL REFERENCES regions(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    status TEXT NOT NULL,              -- draft | issued | in_progress | done | verified
    created_by TEXT,
    created_at TEXT NOT NULL,
    issued_at TEXT, started_at TEXT, done_at TEXT, verified_at TEXT, verified_by TEXT,
    est_hours REAL, est_cost REAL, area_m2 REAL, length_m REAL,
    notes TEXT, completion_photo TEXT
);

CREATE TABLE IF NOT EXISTS work_order_segments (
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    segment_id TEXT NOT NULL,
    job_no INTEGER NOT NULL,
    baseline_dense_pct REAL,
    PRIMARY KEY (work_order_id, segment_id)
);

CREATE TABLE IF NOT EXISTS weather_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    region_id TEXT NOT NULL REFERENCES regions(id) ON DELETE CASCADE,
    feeder_id TEXT,
    issued_at TEXT NOT NULL,
    valid_from TEXT, valid_to TEXT,
    gust_kmh REAL, rain_mm_24h REAL,
    severity INTEGER NOT NULL,         -- 1 watch, 2 warning, 3 severe
    segment_ids TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    name TEXT,
    role TEXT NOT NULL,                -- admin | planner | supervisor | viewer
    region_ids TEXT NOT NULL,
    password_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    region_id TEXT NOT NULL,
    pipeline TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    message TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    user TEXT,
    action TEXT NOT NULL,
    entity TEXT, entity_id TEXT,
    details TEXT
);
"""

_local = threading.local()


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    p = Path(path or DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(SCHEMA)
    return con


def get_con() -> sqlite3.Connection:
    """One connection per thread (FastAPI runs sync endpoints in a threadpool)."""
    path = str(DB_PATH)
    con = getattr(_local, "con", None)
    if con is None or getattr(_local, "path", None) != path:
        con = connect(path)
        _local.con, _local.path = con, path
    return con


def set_db_path(path: Path | str) -> None:
    global DB_PATH
    DB_PATH = Path(path)
    _local.con = None


@contextmanager
def tx(con: sqlite3.Connection):
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise


def rows(cur: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in cur]


def one(con: sqlite3.Connection, sql: str, params: Iterable = ()) -> dict | None:
    r = con.execute(sql, tuple(params)).fetchone()
    return dict(r) if r else None


def audit(con: sqlite3.Connection, user: str | None, action: str, entity: str | None = None,
          entity_id: Any = None, details: dict | None = None) -> None:
    con.execute(
        "INSERT INTO audit_log(at, user, action, entity, entity_id, details) VALUES (?,?,?,?,?,?)",
        (now_iso(), user, action, entity, None if entity_id is None else str(entity_id),
         json.dumps(details or {})),
    )


def start_run(con: sqlite3.Connection, region_id: str, pipeline: str) -> int:
    cur = con.execute(
        "INSERT INTO runs(region_id, pipeline, status, started_at) VALUES (?,?,?,?)",
        (region_id, pipeline, "running", now_iso()),
    )
    con.commit()
    return cur.lastrowid


def finish_run(con: sqlite3.Connection, run_id: int, status: str, message: str = "") -> None:
    con.execute("UPDATE runs SET status=?, finished_at=?, message=? WHERE id=?",
                (status, now_iso(), message[:2000], run_id))
    con.commit()


def latest_scan(con: sqlite3.Connection, region_id: str, include_degraded: bool = False) -> dict | None:
    statuses = ("complete", "degraded") if include_degraded else ("complete",)
    q = f"SELECT * FROM scans WHERE region_id=? AND status IN ({','.join('?' * len(statuses))}) ORDER BY window_end DESC, id DESC LIMIT 1"
    return one(con, q, (region_id, *statuses))


def scored_scan(con: sqlite3.Connection, region_id: str) -> dict | None:
    """The scan the UI shows by default: newest complete scan that has scores.

    A 'degraded' scan is skipped so users keep seeing the previous good scan
    (spec 5.2 step 7)."""
    return one(con, """
        SELECT s.* FROM scans s
        WHERE s.region_id=? AND s.status='complete'
          AND EXISTS (SELECT 1 FROM segment_risk r WHERE r.scan_id=s.id)
        ORDER BY s.window_end DESC, s.id DESC LIMIT 1""", (region_id,))

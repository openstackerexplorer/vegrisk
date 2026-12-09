"""Background jobs for on-demand pipeline runs (one at a time per region)."""
from __future__ import annotations

import logging
import threading
import traceback
from datetime import date

from ..db import get_con
from ..regions import ensure_region

log = logging.getLogger(__name__)
_locks: dict[str, threading.Lock] = {}
_state: dict[str, dict] = {}


def _lock(region_id: str) -> threading.Lock:
    return _locks.setdefault(region_id, threading.Lock())


def status(region_id: str) -> dict:
    return _state.get(region_id, {"running": False})


def submit(region_id: str, pipeline: str, **kw) -> bool:
    """Start a pipeline in a background thread. Returns False if one is already running."""
    lk = _lock(region_id)
    if not lk.acquire(blocking=False):
        return False

    _state[region_id] = {"running": True, "pipeline": pipeline}

    def work():
        try:
            con = get_con()
            cfg = ensure_region(con, region_id)
            if pipeline == "network":
                from ..pipelines.network import build_network
                res = build_network(con, cfg)
            elif pipeline == "scan":
                from ..pipelines.scan import run_scan
                d = kw.get("date")
                res = run_scan(con, cfg, date.fromisoformat(d) if d else None)
            elif pipeline == "score":
                from ..db import latest_scan
                from ..pipelines.score import score_scan
                s = latest_scan(con, region_id, include_degraded=True)
                res = score_scan(con, cfg, s["id"]) if s else {"error": "no scan"}
            elif pipeline == "weather":
                from ..pipelines.weather_check import run_weather_check
                res = run_weather_check(con, cfg)
            else:
                raise ValueError(f"unknown pipeline {pipeline}")
            _state[region_id] = {"running": False, "pipeline": pipeline, "result": res}
        except Exception as e:
            log.error("job %s/%s failed: %s", region_id, pipeline, traceback.format_exc())
            _state[region_id] = {"running": False, "pipeline": pipeline, "error": repr(e)}
        finally:
            lk.release()

    threading.Thread(target=work, daemon=True).start()
    return True

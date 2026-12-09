"""Command line: run pipelines, bootstrap the demo, start the API or the scheduler.

    python -m vegrisk.cli demo              # build the synthetic demo region end to end
    python -m vegrisk.cli network <region>  # P1
    python -m vegrisk.cli scan <region> [--date 2026-10-31]   # P2 + P3
    python -m vegrisk.cli score <region> [--scan-id N]         # P3 only
    python -m vegrisk.cli weather <region>  # P4
    python -m vegrisk.cli user <email> <role> <password> [--regions demo,other]
    python -m vegrisk.cli serve [--port 8000]
    python -m vegrisk.cli scheduler         # monthly scans + 6-hourly weather for every region
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone

from .auth import create_user
from .config import list_region_configs
from .db import get_con, latest_scan, one, scored_scan
from .pipelines.network import build_network
from .pipelines.scan import run_scan
from .pipelines.score import score_scan
from .pipelines.weather_check import run_weather_check
from .pipelines.workorders import create_work_order, set_status
from .regions import ensure_region, get_region_cfg

log = logging.getLogger("vegrisk")

DEMO_USERS = [
    ("admin@vegrisk.local", "admin", "admin123", "Asha (Admin)"),
    ("planner@vegrisk.local", "planner", "planner123", "Ravi (Vegetation planner)"),
    ("supervisor@vegrisk.local", "supervisor", "supervisor123", "Joseph (Field supervisor)"),
    ("manager@vegrisk.local", "viewer", "manager123", "Meera (Operations manager)"),
]

DEMO_SCANS = [date(2026, 5, 31), date(2026, 6, 30), date(2026, 7, 31), date(2026, 8, 31),
              date(2026, 9, 30), date(2026, 10, 31)]


def _top_segments(con, region_id: str, n: int, feeder_prefix: str | None = None) -> list[str]:
    scan = scored_scan(con, region_id)
    q = """SELECT r.segment_id FROM segment_risk r JOIN segments s USING(segment_id)
           WHERE r.scan_id=? AND r.confidence='ok'"""
    params: list = [scan["id"]]
    if feeder_prefix:
        q += " AND s.feeder_id LIKE ?"
        params.append(feeder_prefix + "%")
    q += """ AND r.segment_id NOT IN (SELECT ws.segment_id FROM work_order_segments ws JOIN work_orders w
             ON w.id=ws.work_order_id WHERE w.created_by != 'import') ORDER BY r.score DESC LIMIT ?"""
    params.append(n)
    return [r[0] for r in con.execute(q, params)]


def _backdate(con, wo_id: int, day: str) -> None:
    """Demo history: give a work order a plausible creation date."""
    con.execute("UPDATE work_orders SET created_at=? WHERE id=?", (day + "T08:00:00+00:00", wo_id))
    con.commit()


def bootstrap_demo(con, verbose: bool = True) -> dict:
    """Build the synthetic demo: network, six monthly scans, a realistic trimming history, alerts."""
    def say(*a):
        if verbose:
            print(*a, flush=True)

    t0 = time.time()
    cfg = ensure_region(con, "demo")
    # Start clean so the demo is reproducible.
    for t in ("weather_alerts", "work_orders", "scans", "runs"):
        con.execute(f"DELETE FROM {t} WHERE region_id='demo'")
    con.execute("DELETE FROM segment_metrics WHERE scan_id NOT IN (SELECT id FROM scans)")
    con.execute("DELETE FROM segment_risk WHERE scan_id NOT IN (SELECT id FROM scans)")
    con.execute("DELETE FROM work_order_segments WHERE work_order_id NOT IN (SELECT id FROM work_orders)")
    con.commit()
    for email, role, pw, name in DEMO_USERS:
        create_user(con, email, pw, role, ["*"], name)
    say("P1 network:", build_network(con, cfg))

    planner = "planner@vegrisk.local"
    # Imported trimming records from the previous cycle: these feeders were last cleared in 2023-24,
    # so their time-since-trim factor is now at its maximum.
    for prefix, done in (("MNK", "2023-12-10"), ("KDL", "2024-02-18"), ("TL-220", "2024-01-25")):
        ids = [r[0] for r in con.execute("SELECT segment_id FROM segments WHERE region_id='demo' AND feeder_id LIKE ?",
                                         (prefix + "%",))]
        wo = create_work_order(con, cfg, ids, f"{prefix} feeders - previous cycle (imported record)", "import")
        _backdate(con, wo, done)
        set_status(con, wo, "issued", "import", done + "T00:00:00+00:00")
        set_status(con, wo, "done", "import", done + "T00:00:00+00:00")
        set_status(con, wo, "verified", "import", done + "T00:00:00+00:00")
    for d in DEMO_SCANS:
        s = run_scan(con, cfg, d)
        say(f"P2+P3 scan {d}: status={s['status']} bands={s['scoring']['bands']} verified={s['verified_work_orders']}")
        if d == date(2026, 6, 30):
            wo = create_work_order(con, cfg, _top_segments(con, "demo", 24, "MNK"), "MNK feeders - pre-monsoon backlog", planner)
            _backdate(con, wo, "2026-07-01")
            set_status(con, wo, "issued", planner, "2026-07-02T09:00:00+00:00")
            set_status(con, wo, "in_progress", "supervisor@vegrisk.local", "2026-07-06T08:00:00+00:00")
            set_status(con, wo, "done", "supervisor@vegrisk.local", "2026-07-15T17:00:00+00:00")
        if d == date(2026, 8, 31):
            wo = create_work_order(con, cfg, _top_segments(con, "demo", 30, "KDL"), "KDL feeders - critical spans", planner)
            _backdate(con, wo, "2026-09-01")
            set_status(con, wo, "issued", planner, "2026-09-03T09:00:00+00:00")
            set_status(con, wo, "done", "supervisor@vegrisk.local", "2026-09-20T17:00:00+00:00")
    wo = create_work_order(con, cfg, _top_segments(con, "demo", 18, "PTR"), "PTR feeders - November cycle", planner)
    _backdate(con, wo, "2026-11-01")
    set_status(con, wo, "issued", planner, "2026-11-02T09:00:00+00:00")
    set_status(con, wo, "in_progress", "supervisor@vegrisk.local", "2026-11-04T08:00:00+00:00")
    create_work_order(con, cfg, _top_segments(con, "demo", 12, "VLR"), "VLR feeders - draft plan", planner)
    say("P4 weather:", run_weather_check(con, cfg, notify=False))
    out = {"runtime_s": round(time.time() - t0, 1)}
    say("Demo ready in", out["runtime_s"], "s")
    return out


def scheduler_loop(poll_minutes: int = 15) -> None:
    """Minimal scheduler (spec 5.4 suggests Prefect in production): scan when the latest scan is
    older than the window, check weather every 6 hours."""
    con = get_con()
    last_weather: dict[str, datetime] = {}
    while True:
        for rid in list_region_configs():
            try:
                cfg = ensure_region(con, rid)
                if not con.execute("SELECT 1 FROM segments WHERE region_id=? LIMIT 1", (rid,)).fetchone():
                    log.info("[%s] building network", rid)
                    build_network(con, cfg)
                ls = latest_scan(con, rid, include_degraded=True)
                due = ls is None or (date.today() - date.fromisoformat(ls["window_end"][:10])).days >= cfg["scan"]["window_days"]
                if due and cfg["mode"] == "live":
                    log.info("[%s] running scan", rid)
                    run_scan(con, cfg, date.today())
                now = datetime.now(timezone.utc)
                if rid not in last_weather or now - last_weather[rid] >= timedelta(hours=6):
                    run_weather_check(con, cfg)
                    last_weather[rid] = now
            except Exception:
                log.exception("[%s] scheduled job failed", rid)
        time.sleep(poll_minutes * 60)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="vegrisk")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo")
    for name in ("network", "weather", "init"):
        sp = sub.add_parser(name)
        sp.add_argument("region")
    sp = sub.add_parser("scan")
    sp.add_argument("region")
    sp.add_argument("--date", help="window end date (YYYY-MM-DD), default today")
    sp = sub.add_parser("score")
    sp.add_argument("region")
    sp.add_argument("--scan-id", type=int)
    sp = sub.add_parser("user")
    sp.add_argument("email")
    sp.add_argument("role")
    sp.add_argument("password")
    sp.add_argument("--regions", default="*")
    sp.add_argument("--name")
    sp = sub.add_parser("serve")
    sp.add_argument("--host", default="0.0.0.0")
    sp.add_argument("--port", type=int, default=8000)
    sp = sub.add_parser("scheduler")
    sp.add_argument("--poll-minutes", type=int, default=15)
    a = p.parse_args(argv)

    if a.cmd == "serve":
        import uvicorn
        uvicorn.run("vegrisk.api.app:app", host=a.host, port=a.port)
        return
    if a.cmd == "scheduler":
        scheduler_loop(a.poll_minutes)
        return
    con = get_con()
    if a.cmd == "demo":
        bootstrap_demo(con)
    elif a.cmd == "init":
        print(json.dumps({k: v for k, v in ensure_region(con, a.region).items() if k in ("id", "name", "_epsg", "mode")}))
    elif a.cmd == "network":
        print(json.dumps(build_network(con, ensure_region(con, a.region)), indent=2))
    elif a.cmd == "scan":
        d = date.fromisoformat(a.date) if a.date else None
        print(json.dumps(run_scan(con, ensure_region(con, a.region), d), indent=2, default=str))
    elif a.cmd == "score":
        cfg = get_region_cfg(con, a.region)
        sid = a.scan_id or (latest_scan(con, a.region) or {}).get("id")
        if not sid:
            raise SystemExit("no scan to score")
        print(json.dumps(score_scan(con, cfg, sid), indent=2))
    elif a.cmd == "weather":
        print(json.dumps(run_weather_check(con, get_region_cfg(con, a.region)), indent=2))
    elif a.cmd == "user":
        uid = create_user(con, a.email, a.password, a.role, a.regions.split(","), a.name)
        print(f"user {a.email} ({a.role}) id={uid}")


if __name__ == "__main__":
    main()

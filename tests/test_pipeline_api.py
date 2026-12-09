"""End-to-end: build the synthetic demo, then exercise the API as each role."""
import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client(demo_con):
    from vegrisk.api.app import app
    return TestClient(app)


def login(client, who):
    pw = {"admin": "admin123", "planner": "planner123", "supervisor": "supervisor123", "manager": "manager123"}[who]
    r = client.post("/api/v1/auth/login", json={"email": f"{who}@vegrisk.local", "password": pw})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_pipeline_outputs(demo_con):
    con = demo_con
    n = con.execute("SELECT COUNT(*) FROM segments WHERE region_id='demo'").fetchone()[0]
    assert n > 2000
    scans = con.execute("SELECT status FROM scans WHERE region_id='demo' ORDER BY window_end").fetchall()
    assert len(scans) == 6 and {s[0] for s in scans} <= {"complete", "degraded"}
    assert any(s[0] == "degraded" for s in scans)        # monsoon cloud gaps trip the quality gate
    latest = con.execute("SELECT id FROM scans WHERE status='complete' ORDER BY window_end DESC LIMIT 1").fetchone()[0]
    scored = con.execute("SELECT COUNT(*) FROM segment_risk WHERE scan_id=?", (latest,)).fetchone()[0]
    assert scored == n
    verified = con.execute("SELECT COUNT(*) FROM work_orders WHERE verified_by='scan'").fetchone()[0]
    assert verified >= 1                                  # trimming was detected from imagery
    assert con.execute("SELECT COUNT(*) FROM weather_alerts WHERE status='active'").fetchone()[0] >= 1


def test_network_rebuild_keeps_segment_ids(demo_con):
    from vegrisk.pipelines.network import build_network
    from vegrisk.regions import get_region_cfg
    before = {r[0] for r in demo_con.execute("SELECT segment_id FROM segments WHERE region_id='demo'")}
    res = build_network(demo_con, get_region_cfg(demo_con, "demo"))
    after = {r[0] for r in demo_con.execute("SELECT segment_id FROM segments WHERE region_id='demo'")}
    assert before == after and res["new_ids"] == 0


def test_auth_required_and_roles(client):
    assert client.get("/api/v1/regions").status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": "planner@vegrisk.local", "password": "x"}).status_code == 401
    mgr = login(client, "manager")
    assert client.get("/api/v1/regions", headers=mgr).status_code == 200
    seg = client.get("/api/v1/regions/demo/segments?limit=1", headers=mgr).json()["items"][0]["segment_id"]
    assert client.post("/api/v1/regions/demo/work-orders", headers=mgr, json={"segment_ids": [seg]}).status_code == 403
    assert client.post(f"/api/v1/segments/{seg}/override", headers=mgr,
                       json={"band": "low", "reason": "test"}).status_code == 403
    assert client.post("/api/v1/regions/demo/runs/weather", headers=login(client, "planner")).status_code == 403


def test_segments_list_filters_and_detail(client):
    h = login(client, "planner")
    d = client.get("/api/v1/regions/demo/segments?band=high,critical&limit=20", headers=h).json()
    assert d["total"] > 0 and all(i["band"] in ("high", "critical") for i in d["items"])
    scores = [i["score"] for i in d["items"]]
    assert scores == sorted(scores, reverse=True)
    sid = d["items"][0]["segment_id"]
    det = client.get(f"/api/v1/segments/{sid}", headers=h).json()
    assert det["explanation"] and len(det["factors"]) == 5
    assert abs(sum(f["points"] for f in det["factors"]) - det["risk"]["score"]) < 0.3
    hist = client.get(f"/api/v1/segments/{sid}/history", headers=h).json()
    assert len(hist) == 6
    gj = client.get("/api/v1/regions/demo/segments.geojson", headers=h)
    assert gj.status_code == 200 and len(json.loads(gj.content)["features"]) > 2000
    chip = client.get(f"/api/v1/segments/{sid}/chip?layer=ndvi", headers=h)
    assert chip.status_code == 200 and chip.content[:8] == b"\x89PNG\r\n\x1a\n"
    bb = "76.10,10.45,76.17,10.52"
    inbox = client.get(f"/api/v1/regions/demo/segments?bbox={bb}&limit=5000", headers=h).json()
    assert 0 < inbox["total"] < 2716


def test_override_lifecycle(client):
    h = login(client, "planner")
    sid = client.get("/api/v1/regions/demo/segments?band=low&limit=1", headers=h).json()["items"][0]["segment_id"]
    assert client.post(f"/api/v1/segments/{sid}/override", headers=h,
                       json={"band": "critical", "reason": "bamboo touching conductor"}).status_code == 200
    det = client.get(f"/api/v1/segments/{sid}", headers=h).json()
    assert det["risk"]["override_band"] == "critical"
    listed = client.get("/api/v1/regions/demo/segments?band=critical&limit=5000", headers=h).json()["items"]
    assert sid in {i["segment_id"] for i in listed}
    assert client.delete(f"/api/v1/segments/{sid}/override", headers=h).status_code == 200


def test_work_order_flow_and_exports(client):
    h = login(client, "planner")
    items = client.get("/api/v1/regions/demo/segments?band=high&limit=8", headers=h).json()["items"]
    r = client.post("/api/v1/regions/demo/work-orders", headers=h,
                    json={"segment_ids": [i["segment_id"] for i in items], "title": "Test WO"})
    assert r.status_code == 201
    wo = r.json()["work_order"]
    assert wo["status"] == "draft" and wo["est_cost"] > 0
    # Invalid jump is refused.
    assert client.patch(f"/api/v1/work-orders/{wo['id']}", headers=h, json={"status": "verified"}).status_code == 409
    assert client.patch(f"/api/v1/work-orders/{wo['id']}", headers=h, json={"status": "issued"}).status_code == 200
    sup = login(client, "supervisor")
    assert client.patch(f"/api/v1/work-orders/{wo['id']}", headers=sup, json={"status": "in_progress"}).status_code == 200
    assert client.patch(f"/api/v1/work-orders/{wo['id']}", headers=sup,
                        json={"status": "done", "at": "2026-11-04T12:00:00+00:00"}).status_code == 200
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    assert client.post(f"/api/v1/work-orders/{wo['id']}/photo", headers=sup,
                       files={"file": ("span.png", png, "image/png")}).status_code == 200
    pdf = client.get(f"/api/v1/work-orders/{wo['id']}/export?format=pdf", headers=h)
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
    csv = client.get(f"/api/v1/work-orders/{wo['id']}/export?format=csv", headers=h)
    assert csv.status_code == 200 and len(csv.text.strip().splitlines()) == 9
    assert client.patch(f"/api/v1/work-orders/{wo['id']}", headers=sup, json={"status": "verified"}).status_code == 200


def test_dashboard(client):
    d = client.get("/api/v1/regions/demo/dashboard", headers=login(client, "manager")).json()
    k = d["kpis"]
    assert k["high_critical_km"] > 0 and k["coverage_pct"] > 50 and len(d["trend"]) == 6
    assert d["by_feeder"] and k["estimated_clearing_cost"] > 0


def test_tiles(client):
    h = login(client, "planner")
    # A z14 tile over the middle of the demo district.
    import math
    lon, lat, z = 76.17, 10.52, 14
    x = int((lon + 180) / 360 * 2 ** z)
    y = int((1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * 2 ** z)
    for layer in ("ndvi", "rgb", "canopy"):
        r = client.get(f"/tiles/demo/{layer}/{z}/{x}/{y}.png", headers=h)
        assert r.status_code == 200 and len(r.content) > 1000, layer


def test_admin_config_and_upload(client):
    a = login(client, "admin")
    bad = client.put("/api/v1/regions/demo/config?rescore=false", headers=a,
                     json={"scoring": {"weights": {"height": 0.9}}})
    assert bad.status_code == 422
    ok = client.put("/api/v1/regions/demo/config?rescore=false", headers=a, json={"weather": {"gust_kmh": 55}})
    assert ok.status_code == 200 and ok.json()["config"]["weather"]["gust_kmh"] == 55
    client.put("/api/v1/regions/demo/config?rescore=false", headers=a, json={"weather": {"gust_kmh": 50}})
    gj = {"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"voltage_kv": 11, "feeder_id": "CUST-1"},
          "geometry": {"type": "LineString", "coordinates": [[76.20, 10.47], [76.21, 10.475]]}}]}
    r = client.post("/api/v1/regions/demo/lines?rebuild=false", headers=a,
                    files={"file": ("lines.geojson", json.dumps(gj).encode(), "application/geo+json")})
    assert r.status_code == 202 and r.json()["lines"] == 1

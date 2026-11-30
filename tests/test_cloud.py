"""Unit and integration tests for the cloud side (no broker or database needed).

    pip install pytest mongomock flask paho-mqtt pymongo
    pytest -q tests
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import mongomock
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "cloud", "ingestor"))
sys.path.insert(0, os.path.join(ROOT, "cloud", "web"))

import analytics  # noqa: E402
from ingestor import Ingestor, clean_telemetry, parse_links  # noqa: E402
from app import create_app  # noqa: E402

CFG = {"height_cm": 30, "warn_cm": 10, "danger_cm": 18}


# ----------------------------------------------------------------- analytics
def test_rise_rate_is_least_squares_slope():
    pts = [(-4, 2.0), (-3, 3.0), (-2, 4.0), (-1, 5.0), (0, 6.0)]
    assert analytics.rise_rate_cm_per_min(pts) == 1.0


def test_rise_rate_needs_enough_data():
    assert analytics.rise_rate_cm_per_min([(-0.1, 1), (0, 2)]) is None
    assert analytics.rise_rate_cm_per_min([(-0.2, 1), (-0.1, 1), (-0.05, 1), (0, 1)]) is None  # span too short


def test_eta():
    assert analytics.eta_minutes(12, 18, 1.0) == 6.0
    assert analytics.eta_minutes(20, 18, 1.0) == 0.0
    assert analytics.eta_minutes(12, 18, 0.01) is None      # not really rising
    assert analytics.eta_minutes(12, 18, -1) is None
    assert analytics.eta_minutes(2, 18, 0.06) is None       # beyond 2 h horizon


@pytest.mark.parametrize("kwargs,expected", [
    (dict(level=3), "normal"),
    (dict(level=3, raining=True), "watch"),
    (dict(level=3, rate=0.8), "watch"),
    (dict(level=11), "warning"),
    (dict(level=8, rate=1.2, eta_danger=8.3), "warning"),     # predictive early warning
    (dict(level=18.5), "danger"),
    (dict(level=3, upstream={"risk": "danger", "name": "Upstream"}), "warning"),
    (dict(level=3, upstream={"risk": "warning"}), "watch"),
    (dict(level=None), "unknown"),
])
def test_assess_risk(kwargs, expected):
    args = dict(level=None, warn=10, danger=18)
    args.update(kwargs)
    risk, reasons = analytics.assess_risk(**args)
    assert risk == expected
    assert reasons or risk == "normal"


def test_clean_telemetry_rejects_bad_types():
    out = clean_telemetry({"level_cm": "DROP TABLE", "raining": "yes", "state": 5, "temp_c": 29.5, "cfg": {"warn_cm": 12}})
    assert out["level_cm"] is None and out["raining"] is None and out["state"] is None
    assert out["temp_c"] == 29.5 and out["cfg"]["warn_cm"] == 12.0 and out["cfg"]["danger_cm"] == 18.0


def test_parse_links():
    assert parse_links("upstream>downstream, a > b") == {"downstream": "upstream", "b": "a"}


# --------------------------------------------------------------- integration
class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def tick(self, seconds):
        self.t += timedelta(seconds=seconds)


class FakePublisher:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload):
        self.sent.append((topic, payload))
        return True


def telemetry(node, level, raining=False):
    return json.dumps({"node": node, "name": node.title(), "level_cm": level, "distance_cm": 30 - level,
                       "level_pct": level / 30 * 100, "rain_pct": 70 if raining else 0, "raining": raining,
                       "temp_c": 29.0, "hum_pct": 80.0, "state": "NORMAL", "gate": "open", "gate_mode": "auto",
                       "muted": False, "rssi": -60, "cfg": CFG}).encode()


@pytest.fixture
def stack():
    db = mongomock.MongoClient(tz_aware=True).floodwatch
    clock = Clock()
    ing = Ingestor(db, parse_links("upstream>downstream"), clock=clock)
    pub = FakePublisher()
    app = create_app(db=db, publisher=pub, clock=clock)
    return db, clock, ing, pub, app.test_client()


def test_storm_flow_end_to_end(stack):
    db, clock, ing, pub, client = stack
    ing.handle("flood/upstream/status", b'{"node":"upstream","online":true,"name":"Upstream"}')
    ing.handle("flood/downstream/status", b'{"node":"downstream","online":true,"name":"Downstream"}')

    # 1 minute of steady low water, then the upstream rises 1 cm/min for 4 minutes
    level = 3.0
    for i in range(60):                       # every 5 s
        if i >= 12:
            level += 1.0 / 12
        ing.handle("flood/upstream/telemetry", telemetry("upstream", round(level, 2), raining=i >= 6))
        ing.handle("flood/downstream/telemetry", telemetry("downstream", 3.0))
        clock.tick(5)

    up = db.nodes.find_one({"_id": "upstream"})
    assert 0.9 <= up["rise_rate_cm_min"] <= 1.1
    assert up["eta_danger_min"] is not None and up["risk"] in ("watch", "warning")

    # push upstream into danger -> downstream must be warned through the link
    for _ in range(3):
        ing.handle("flood/upstream/telemetry", telemetry("upstream", 19.0, raining=True))
        clock.tick(5)
    ing.handle("flood/downstream/telemetry", telemetry("downstream", 3.0))
    down = db.nodes.find_one({"_id": "downstream"})
    assert db.nodes.find_one({"_id": "upstream"})["risk"] == "danger"
    assert down["risk"] == "warning" and any("DANGER" in r for r in down["reasons"])

    # API
    nodes = client.get("/api/nodes").get_json()
    assert nodes["overall_risk"] == "danger"
    assert [n["node"] for n in nodes["nodes"]] == ["upstream", "downstream"]
    assert all(n["online"] for n in nodes["nodes"])

    readings = client.get("/api/readings?minutes=60").get_json()
    assert set(readings["series"]) == {"upstream", "downstream"}
    assert readings["series"]["upstream"][-1]["level_cm"] == 19.0

    alerts = client.get("/api/alerts").get_json()["alerts"]
    assert any(a["node"] == "upstream" and a["to"] == "danger" for a in alerts)

    stats = client.get("/api/stats?hours=24").get_json()["nodes"]
    up_stats = next(s for s in stats if s["node"] == "upstream")
    assert up_stats["max_level_cm"] == 19.0 and up_stats["rain_minutes"] > 0 and up_stats["warning_alerts"] >= 1

    csv_text = client.get("/api/export.csv?hours=1").get_data(as_text=True)
    assert csv_text.splitlines()[0].startswith("ts,node,level_cm")
    assert len(csv_text.splitlines()) > 70

    page = client.get("/")
    assert page.status_code == 200 and b"FloodWatch" in page.data


def test_offline_detection(stack):
    db, clock, ing, pub, client = stack
    ing.handle("flood/upstream/status", b'{"node":"upstream","online":true}')
    ing.handle("flood/upstream/telemetry", telemetry("upstream", 4.0))
    ing.handle("flood/upstream/status", b'{"node":"upstream","online":false}')   # MQTT last will
    node = client.get("/api/nodes").get_json()["nodes"][0]
    assert node["online"] is False
    assert db.alerts.find_one({"type": "connection", "to": "offline"}) is not None

    # silent node: online flag true but no reading for > 30 s
    ing.handle("flood/upstream/status", b'{"node":"upstream","online":true}')
    clock.tick(45)
    assert client.get("/api/nodes").get_json()["nodes"][0]["online"] is False


def test_commands_are_validated_and_published(stack):
    db, clock, ing, pub, client = stack
    r = client.post("/api/nodes/upstream/command", json={"cmd": "gate", "value": "close"})
    assert r.status_code == 202
    assert pub.sent[-1] == ("flood/upstream/cmd", {"cmd": "gate", "value": "close"})
    assert client.post("/api/nodes/upstream/command", json={"cmd": "mute", "minutes": 999}).status_code == 202
    assert pub.sent[-1][1] == {"cmd": "mute", "minutes": 120}
    assert client.post("/api/nodes/upstream/command", json={"cmd": "reboot"}).status_code == 400
    assert client.post("/api/nodes/upstream/command", json={"cmd": "gate", "value": "sideways"}).status_code == 400
    assert client.post("/api/nodes/bad$id/command", json={"cmd": "test"}).status_code == 400
    assert db.commands.count_documents({}) == 2


def test_bad_messages_are_ignored(stack):
    db, clock, ing, pub, client = stack
    assert ing.handle("flood/upstream/telemetry", b"not json") is None
    assert ing.handle("flood/upstream/telemetry", b"[1,2,3]") is None
    assert ing.handle("other/topic", b"{}") is None
    assert db.readings.count_documents({}) == 0


def test_optional_basic_auth(monkeypatch):
    monkeypatch.setenv("DASHBOARD_USER", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "s3cret")
    db = mongomock.MongoClient(tz_aware=True).floodwatch
    client = create_app(db=db, publisher=FakePublisher()).test_client()
    assert client.get("/api/nodes").status_code == 401
    import base64
    token = base64.b64encode(b"admin:s3cret").decode()
    assert client.get("/api/nodes", headers={"Authorization": f"Basic {token}"}).status_code == 200
    assert client.get("/healthz").status_code == 200


def test_hysteresis_on_level_thresholds():
    assert analytics.assess_risk(17.5, 10, 18, previous="danger")[0] == "danger"
    assert analytics.assess_risk(16.9, 10, 18, previous="danger")[0] == "warning"
    assert analytics.assess_risk(9.5, 10, 18, previous="warning")[0] == "warning"
    assert analytics.assess_risk(8.9, 10, 18, previous="warning")[0] == "normal"
    assert analytics.assess_risk(17.5, 10, 18, previous="warning")[0] == "warning"


def test_no_alert_flapping_around_a_threshold(stack):
    db, clock, ing, pub, client = stack
    for lvl in [17.0, 18.1, 17.9, 18.2, 17.8, 18.0, 17.95, 16.5]:   # ripples around 18 cm
        ing.handle("flood/upstream/telemetry", telemetry("upstream", lvl))
        clock.tick(5)
    transitions = [(a["from"], a["to"]) for a in db.alerts.find({"node": "upstream", "type": "risk"}).sort("ts", 1)]
    assert transitions == [("unknown", "warning"), ("warning", "danger")]
    node = db.nodes.find_one({"_id": "upstream"})
    assert node["risk"] == "danger" and any("holding" in r for r in node["reasons"])
    for _ in range(14):                       # water falls, hold time (60 s) runs out
        ing.handle("flood/upstream/telemetry", telemetry("upstream", 12.0))
        clock.tick(5)
    assert db.nodes.find_one({"_id": "upstream"})["risk"] == "warning"

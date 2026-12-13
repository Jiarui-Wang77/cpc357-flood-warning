"""End-to-end check against a real Mosquitto broker (no Docker / MongoDB needed).

Starts mosquitto with the project's ACL and fresh passwords, runs the ingestor
and the web app in this process (sharing an in-memory mongomock database),
starts the node simulator as a separate process, then checks the data path,
the command path (dashboard -> MQTT -> node) and the ACL.

    python tests/e2e_local.py            # needs mosquitto + mosquitto_passwd on PATH
    E2E_TWIN=1 python tests/e2e_local.py # downstream played by the virtual node (twin.py)
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import mongomock
import paho.mqtt.client as mqtt
from werkzeug.serving import make_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "cloud", "ingestor"))
sys.path.insert(0, os.path.join(ROOT, "cloud", "web"))
from ingestor import Ingestor, parse_links  # noqa: E402
from twin import TwinModel, TwinService  # noqa: E402
from app import MqttPublisher, create_app  # noqa: E402

PORT = int(os.getenv("E2E_MQTT_PORT", "18830"))
WEB_PORT = int(os.getenv("E2E_WEB_PORT", "8088"))
NODE_PASS, CLOUD_PASS = "node-pass", "cloud-pass"
TWIN = os.getenv("E2E_TWIN", "0") == "1"
TWIN_LAG_S = 30.0   # 5 scenario minutes at 6 s per scenario minute


def start_broker(tmp):
    cfg_dir = os.path.join(tmp, "config")
    os.makedirs(cfg_dir)
    shutil.copy(os.path.join(ROOT, "cloud", "mosquitto", "config", "acl"), cfg_dir)
    passwd = os.path.join(cfg_dir, "passwd")
    subprocess.run(["mosquitto_passwd", "-b", "-c", passwd, "floodnode", NODE_PASS], check=True)
    subprocess.run(["mosquitto_passwd", "-b", passwd, "floodcloud", CLOUD_PASS], check=True)
    conf = open(os.path.join(ROOT, "cloud", "mosquitto", "config", "mosquitto.conf")).read()
    conf = (conf.replace("listener 1883", f"listener {PORT} 127.0.0.1")
                .replace("/mosquitto/config/", cfg_dir + "/")
                .replace("persistence true", "persistence false")
                .replace("persistence_location /mosquitto/data/", ""))
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        conf += "\nuser root\n"   # test only: the Docker image chowns its own files instead
    conf_path = os.path.join(cfg_dir, "mosquitto.conf")
    open(conf_path, "w").write(conf)
    os.chmod(passwd, 0o600)
    proc = subprocess.Popen(["mosquitto", "-c", conf_path], stdout=open(os.path.join(tmp, "broker.log"), "w"),
                            stderr=subprocess.STDOUT)
    time.sleep(1.0)
    assert proc.poll() is None, open(os.path.join(tmp, "broker.log")).read()
    return proc


def start_ingestor(db):
    ing = Ingestor(db, parse_links("upstream>downstream"), window_s=60)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="e2e-ingestor")
    client.username_pw_set("floodcloud", CLOUD_PASS)
    client.on_connect = lambda c, u, f, rc, p: c.subscribe([("flood/+/telemetry", 1), ("flood/+/status", 1)])
    client.on_message = lambda c, u, m: ing.handle(m.topic, m.payload)
    client.connect("127.0.0.1", PORT)
    client.loop_start()
    return client


def get(path):
    with urllib.request.urlopen(f"http://127.0.0.1:{WEB_PORT}{path}", timeout=5) as r:
        return json.loads(r.read())


def post(path, body):
    req = urllib.request.Request(f"http://127.0.0.1:{WEB_PORT}{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read())


def acl_blocks_node_from_reading_telemetry():
    """A field node must not be able to subscribe to other nodes' telemetry."""
    got = []
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="e2e-acl")
    c.username_pw_set("floodnode", NODE_PASS)
    c.on_message = lambda cl, u, m: got.append(m.topic)
    c.connect("127.0.0.1", PORT)
    c.loop_start()
    c.subscribe("flood/+/telemetry")
    time.sleep(3)
    c.loop_stop()
    c.disconnect()
    return not got


def wrong_password_rejected():
    result = {}
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="e2e-bad")
    c.username_pw_set("floodnode", "wrong")
    c.on_connect = lambda cl, u, f, rc, p: result.setdefault("rc", rc)
    c.connect("127.0.0.1", PORT)
    c.loop_start()
    time.sleep(1.5)
    c.loop_stop()
    return result.get("rc") is not None and result["rc"].is_failure


def main(keep_running=0):
    tmp = tempfile.mkdtemp(prefix="floodwatch-e2e-")
    broker = start_broker(tmp)
    sim = None
    twin_stop = threading.Event()
    try:
        db = mongomock.MongoClient(tz_aware=True).floodwatch
        ingest_client = start_ingestor(db)
        publisher = MqttPublisher("127.0.0.1", PORT, "floodcloud", CLOUD_PASS)
        server = make_server("127.0.0.1", WEB_PORT, create_app(db=db, publisher=publisher), threaded=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        if TWIN:   # the cloud's virtual downstream node follows the (simulated) upstream board
            model = TwinModel(lag_s=TWIN_LAG_S, gain=0.9, base_cm=1.0)
            twin = TwinService(model, "upstream", "127.0.0.1", PORT, "floodcloud", CLOUD_PASS, interval_s=1)
            threading.Thread(target=twin.run, args=(twin_stop,), daemon=True).start()
        sim = subprocess.Popen([sys.executable, os.path.join(ROOT, "simulator", "sim_nodes.py"),
                                "--port", str(PORT), "--password", NODE_PASS, "--interval", "1",
                                "--nodes", "upstream" if TWIN else "upstream,downstream",
                                "--minute-seconds", os.getenv("E2E_MINUTE_SECONDS", "6")],
                               stdout=open(os.path.join(tmp, "sim.log"), "w"), stderr=subprocess.STDOUT)
        checks = {}

        time.sleep(6)
        nodes = get("/api/nodes")["nodes"]
        checks["both nodes online"] = sorted(n["node"] for n in nodes) == ["downstream", "upstream"] and all(n["online"] for n in nodes)

        status, resp = post("/api/nodes/downstream/command", {"cmd": "gate", "value": "close"})
        time.sleep(2.5)
        down = next(n for n in get("/api/nodes")["nodes"] if n["node"] == "downstream")
        checks["command reached node (gate closed)"] = status == 202 and down["gate"] == "closed" and down["gate_mode"] == "closed"
        post("/api/nodes/downstream/command", {"cmd": "gate", "value": "auto"})

        checks["ACL stops a node reading telemetry"] = acl_blocks_node_from_reading_telemetry()
        checks["wrong password rejected"] = wrong_password_rejected()

        # let the storm develop (upstream reaches danger about 70 s after start at 6 s per scenario minute)
        deadline = time.time() + 110
        risks = set()
        while time.time() < deadline:
            for n in get("/api/nodes")["nodes"]:
                risks.add((n["node"], n["risk"]))
            if ("upstream", "danger") in risks and ("downstream", "warning") in risks:
                break
            time.sleep(1)
        if TWIN:   # also wait for the delayed water to reach the virtual downstream point
            deadline = time.time() + TWIN_LAG_S + 30
            while time.time() < deadline:
                down = next(n for n in get("/api/nodes")["nodes"] if n["node"] == "downstream")
                if (down.get("level_cm") or 0) >= 9:
                    break
                time.sleep(1)
        checks["upstream reached DANGER"] = ("upstream", "danger") in risks
        alerts = get("/api/alerts?limit=100")["alerts"]
        early = [a for a in alerts if a["node"] == "downstream" and a["to"] == "warning"
                 and a["level_cm"] is not None and a["level_cm"] < 10]
        checks["downstream warned early (own level still below 10 cm)"] = bool(early)
        if early:
            print("  early warning reasons:", early[-1]["reasons"], "level", early[-1]["level_cm"])
        checks["alerts recorded"] = any(a["to"] == "danger" for a in alerts)
        flaps = 0
        for node in ("upstream", "downstream"):
            risk_alerts = sorted((a for a in alerts if a["node"] == node and a["type"] == "risk"), key=lambda a: a["ts"])
            for a, b in zip(risk_alerts, risk_alerts[1:]):
                if a["from"] == b["to"] and a["to"] == b["from"]:
                    flaps += 1
        checks["no alert flapping"] = flaps == 0
        readings = get("/api/readings?minutes=10")["series"]
        checks["history stored"] = all(len(readings.get(n, [])) > 20 for n in ("upstream", "downstream"))
        if TWIN:
            def first_over(node, cm):
                return next((r["t"] for r in readings[node] if (r["level_cm"] or 0) >= cm), None)
            t_up, t_down = first_over("upstream", 10), first_over("downstream", 9)
            lag = (t_down - t_up) / 1000 if t_up and t_down else None
            print(f"  virtual downstream crossed 9 cm {lag} s after upstream crossed 10 cm (set lag {TWIN_LAG_S} s)")
            checks["virtual downstream follows upstream with the flow delay"] = lag is not None and TWIN_LAG_S - 8 <= lag <= TWIN_LAG_S + 12
            down = next(n for n in get("/api/nodes")["nodes"] if n["node"] == "downstream")
            checks["virtual node marked as virtual"] = down.get("fw") == "twin-1.0" and "virtual" in (down.get("ip") or "")

        print("\nEnd-to-end results")
        for name, ok in checks.items():
            print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        if keep_running:
            print(f"\nDashboard at http://127.0.0.1:{WEB_PORT}/ for {keep_running} s ...")
            time.sleep(keep_running)
        ingest_client.loop_stop()
        server.shutdown()
        return all(checks.values())
    finally:
        twin_stop.set()
        if sim:
            sim.terminate()
        broker.terminate()
        print(f"logs: {tmp}")


if __name__ == "__main__":
    ok = main(int(os.getenv("E2E_KEEP_RUNNING", "0")))
    sys.exit(0 if ok else 1)

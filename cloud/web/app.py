"""FloodWatch web application: REST API + dashboard + remote commands.

Reads what the ingestor stored in MongoDB and publishes operator commands
(mute buzzer, force gate, test) back to the nodes over MQTT.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, Response, abort, jsonify, render_template, request

log = logging.getLogger("web")

ONLINE_TIMEOUT = timedelta(seconds=int(os.getenv("ONLINE_TIMEOUT_S", "30")))
NODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
RISK_LEVELS = ("normal", "watch", "warning", "danger")
MAX_GAP_S = 60  # gaps longer than this (node offline) are not counted as time in a state


def as_utc(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt):
    dt = as_utc(dt)
    return dt.isoformat().replace("+00:00", "Z") if dt else None


def epoch_ms(dt):
    dt = as_utc(dt)
    return int(dt.timestamp() * 1000) if dt else None


class MqttPublisher:
    """Keeps one MQTT connection open for sending commands."""

    def __init__(self, host, port, user, password):
        import paho.mqtt.client as mqtt

        self._connected = threading.Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"floodwatch-web-{os.getpid()}")
        self.client.username_pw_set(user, password)
        self.client.on_connect = lambda c, u, f, rc, p: self._connected.set() if not rc.is_failure else None
        self.client.on_disconnect = lambda c, u, f, rc, p: self._connected.clear()
        self.client.reconnect_delay_set(1, 30)
        self.client.connect_async(host, port, keepalive=30)
        self.client.loop_start()

    def publish(self, topic: str, payload: dict) -> bool:
        if not self._connected.wait(timeout=3):
            return False
        info = self.client.publish(topic, json.dumps(payload), qos=1)
        return info.rc == 0


def create_app(db=None, publisher=None, clock=None):
    app = Flask(__name__)
    clock = clock or (lambda: datetime.now(timezone.utc))

    if db is None:
        from pymongo import MongoClient

        db = MongoClient(os.getenv("MONGO_URI", "mongodb://localhost:27017"),
                         tz_aware=True)[os.getenv("MONGO_DB", "floodwatch")]
    if publisher is None:
        publisher = MqttPublisher(os.getenv("MQTT_HOST", "localhost"), int(os.getenv("MQTT_PORT", "1883")),
                                  os.getenv("MQTT_USER", "floodcloud"), os.getenv("MQTT_PASS", ""))

    dash_user = os.getenv("DASHBOARD_USER", "")
    dash_pass = os.getenv("DASHBOARD_PASSWORD", "")

    def protected(view):
        """Optional HTTP Basic auth, switched on by setting DASHBOARD_PASSWORD."""
        @wraps(view)
        def wrapper(*args, **kwargs):
            if dash_pass:
                auth = request.authorization
                if not auth or auth.username != dash_user or auth.password != dash_pass:
                    return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="FloodWatch"'})
            return view(*args, **kwargs)
        return wrapper

    # ------------------------------------------------------------- helpers
    def node_view(doc):
        now = clock()
        last_seen = as_utc(doc.get("last_seen"))
        online = bool(doc.get("online")) and last_seen is not None and now - last_seen <= ONLINE_TIMEOUT
        keys = ("name", "level_cm", "level_pct", "distance_cm", "rain_pct", "rain_raw", "raining",
                "temp_c", "hum_pct", "state", "gate", "gate_mode", "muted", "rssi", "risk", "reasons",
                "rise_rate_cm_min", "eta_warn_min", "eta_danger_min", "cfg", "ip", "fw", "upstream")
        view = {k: doc.get(k) for k in keys}
        view.update(node=doc["_id"], online=online, last_seen=iso(last_seen),
                    age_s=round((now - last_seen).total_seconds()) if last_seen else None)
        if not view["name"]:
            view["name"] = doc["_id"]
        return view

    def minutes_arg(default=60, maximum=7 * 24 * 60):
        try:
            return max(1, min(int(request.args.get("minutes", default)), maximum))
        except ValueError:
            abort(400, "minutes must be an integer")

    # -------------------------------------------------------------- pages
    @app.get("/")
    @protected
    def index():
        return render_template("index.html")

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "time": iso(clock())}

    # ---------------------------------------------------------------- API
    @app.get("/api/nodes")
    @protected
    def api_nodes():
        nodes = [node_view(d) for d in db.nodes.find({}).sort("_id", 1)]
        order = {"upstream": 0, "downstream": 1}
        nodes.sort(key=lambda n: (order.get(n["node"], 9), n["node"]))
        overall = max((n["risk"] for n in nodes if n["online"] and n["risk"] in RISK_LEVELS),
                      key=RISK_LEVELS.index, default="normal")
        return jsonify({"time": iso(clock()), "overall_risk": overall, "nodes": nodes})

    @app.get("/api/readings")
    @protected
    def api_readings():
        minutes = minutes_arg()
        max_points = max(50, min(int(request.args.get("max_points", 600)), 5000))
        since = clock() - timedelta(minutes=minutes)
        query = {"ts": {"$gte": since}}
        node = request.args.get("node")
        if node:
            if not NODE_RE.match(node):
                abort(400, "bad node id")
            query["node"] = node
        fields = {"_id": 0, "node": 1, "ts": 1, "level_cm": 1, "rain_pct": 1, "temp_c": 1, "hum_pct": 1,
                  "risk": 1, "state": 1, "rise_rate_cm_min": 1}
        series = {}
        for doc in db.readings.find(query, fields).sort("ts", 1):
            series.setdefault(doc["node"], []).append(doc)
        out = {}
        for name, docs in series.items():
            step = max(1, -(-len(docs) // max_points))   # ceil division -> stride
            picked = docs[::step]
            if picked[-1] is not docs[-1]:
                picked.append(docs[-1])
            out[name] = [{"t": epoch_ms(d["ts"]), "level_cm": d.get("level_cm"), "rain_pct": d.get("rain_pct"),
                          "temp_c": d.get("temp_c"), "hum_pct": d.get("hum_pct"), "risk": d.get("risk"),
                          "rate": d.get("rise_rate_cm_min")} for d in picked]
        return jsonify({"minutes": minutes, "series": out})

    @app.get("/api/alerts")
    @protected
    def api_alerts():
        limit = max(1, min(int(request.args.get("limit", 30)), 200))
        alerts = []
        for a in db.alerts.find({}).sort("ts", -1).limit(limit):
            alerts.append({"ts": iso(a["ts"]), "node": a.get("node"), "name": a.get("name"),
                           "type": a.get("type"), "from": a.get("from"), "to": a.get("to"),
                           "level_cm": a.get("level_cm"), "reasons": a.get("reasons") or []})
        return jsonify({"alerts": alerts})

    @app.get("/api/stats")
    @protected
    def api_stats():
        hours = max(1, min(int(request.args.get("hours", 24)), 24 * 7))
        since = clock() - timedelta(hours=hours)
        per_node = {}
        cursor = db.readings.find({"ts": {"$gte": since}},
                                  {"_id": 0, "node": 1, "ts": 1, "level_cm": 1, "raining": 1, "risk": 1, "name": 1}
                                  ).sort("ts", 1)
        last_ts = {}
        for d in cursor:
            n = d["node"]
            s = per_node.setdefault(n, {"node": n, "name": d.get("name") or n, "readings": 0, "max_level_cm": None,
                                        "sum_level": 0.0, "level_count": 0, "rain_s": 0.0,
                                        "time_s": {r: 0.0 for r in RISK_LEVELS}})
            s["readings"] += 1
            lvl = d.get("level_cm")
            if lvl is not None:
                s["max_level_cm"] = lvl if s["max_level_cm"] is None else max(s["max_level_cm"], lvl)
                s["sum_level"] += lvl
                s["level_count"] += 1
            ts = as_utc(d["ts"])
            if n in last_ts:
                gap = min((ts - last_ts[n]).total_seconds(), MAX_GAP_S)
                if d.get("raining"):
                    s["rain_s"] += gap
                if d.get("risk") in RISK_LEVELS:
                    s["time_s"][d["risk"]] += gap
            last_ts[n] = ts
        alert_counts = {}
        for a in db.alerts.find({"ts": {"$gte": since}, "type": "risk"}, {"node": 1, "to": 1}):
            if a.get("to") in ("warning", "danger"):
                alert_counts[a["node"]] = alert_counts.get(a["node"], 0) + 1
        order = {"upstream": 0, "downstream": 1}
        result = []
        for n, s in sorted(per_node.items(), key=lambda kv: (order.get(kv[0], 9), kv[0])):
            result.append({
                "node": n, "name": s["name"], "readings": s["readings"],
                "max_level_cm": s["max_level_cm"],
                "avg_level_cm": round(s["sum_level"] / s["level_count"], 1) if s["level_count"] else None,
                "rain_minutes": round(s["rain_s"] / 60, 1),
                "minutes_by_risk": {r: round(v / 60, 1) for r, v in s["time_s"].items()},
                "warning_alerts": alert_counts.get(n, 0),
            })
        return jsonify({"hours": hours, "nodes": result})

    @app.get("/api/export.csv")
    @protected
    def api_export():
        hours = max(1, min(int(request.args.get("hours", 24)), 24 * 30))
        since = clock() - timedelta(hours=hours)
        cols = ["ts", "node", "level_cm", "distance_cm", "level_pct", "rain_pct", "raining", "temp_c", "hum_pct",
                "state", "risk", "rise_rate_cm_min", "eta_danger_min", "gate", "rssi"]
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(cols)
        for d in db.readings.find({"ts": {"$gte": since}}).sort("ts", 1):
            writer.writerow([iso(d["ts"]) if c == "ts" else d.get(c) for c in cols])
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=floodwatch_{hours}h.csv"})

    @app.post("/api/nodes/<node>/command")
    @protected
    def api_command(node):
        if not NODE_RE.match(node):
            abort(400, "bad node id")
        body = request.get_json(silent=True) or {}
        cmd = body.get("cmd")
        payload = {"cmd": cmd}
        if cmd == "mute":
            try:
                payload["minutes"] = max(1, min(int(body.get("minutes", 10)), 120))
            except (TypeError, ValueError):
                abort(400, "minutes must be a number")
        elif cmd == "gate":
            value = body.get("value")
            if value not in ("open", "close", "auto"):
                abort(400, "gate value must be open, close or auto")
            payload["value"] = value
        elif cmd not in ("unmute", "test"):
            abort(400, "unknown command")
        ok = publisher.publish(f"flood/{node}/cmd", payload)
        db.commands.insert_one({"ts": clock(), "node": node, "payload": payload, "sent": ok,
                                "by": request.remote_addr})
        if not ok:
            return jsonify({"ok": False, "error": "MQTT broker not reachable"}), 503
        return jsonify({"ok": True, "sent": payload}), 202

    @app.errorhandler(400)
    def bad_request(err):
        return jsonify({"ok": False, "error": getattr(err, "description", "bad request")}), 400

    return app


if __name__ == "__main__":  # local development: python app.py
    logging.basicConfig(level=logging.INFO)
    create_app().run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")), debug=False)

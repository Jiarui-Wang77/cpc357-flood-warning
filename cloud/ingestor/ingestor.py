"""FloodWatch ingestor: MQTT -> validation -> analytics -> MongoDB.

Subscribes to flood/+/telemetry and flood/+/status, enriches every reading with
rate-of-rise, time-to-danger and a risk level, and stores:

  readings  one document per telemetry message (time series)
  nodes     latest snapshot per node (what the dashboard cards show)
  alerts    one document whenever a node's risk level or online state changes
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

import analytics

log = logging.getLogger("ingestor")

NUMERIC_FIELDS = ("distance_cm", "level_cm", "level_pct", "rain_raw", "rain_pct",
                  "temp_c", "hum_pct", "rssi", "seq", "uptime_s")
TEXT_FIELDS = ("name", "state", "gate", "gate_mode")
BOOL_FIELDS = ("raining", "muted")
DEFAULT_CFG = {"height_cm": 30.0, "warn_cm": 10.0, "danger_cm": 18.0}
UPSTREAM_MAX_AGE = timedelta(minutes=2)


def as_utc(dt):
    """MongoDB may hand back naive datetimes; they are always UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if isinstance(value, float) else value
    return None


def clean_telemetry(data: dict) -> dict:
    """Keep only known fields with the right types (never trust device input)."""
    out = {}
    for key in NUMERIC_FIELDS:
        out[key] = _num(data.get(key))
    for key in TEXT_FIELDS:
        v = data.get(key)
        out[key] = str(v)[:64] if isinstance(v, str) else None
    for key in BOOL_FIELDS:
        out[key] = bool(data.get(key)) if isinstance(data.get(key), bool) else None
    cfg = data.get("cfg") if isinstance(data.get("cfg"), dict) else {}
    out["cfg"] = {k: float(_num(cfg.get(k)) or v) for k, v in DEFAULT_CFG.items()}
    return out


def parse_links(spec: str) -> dict:
    """"upstream>downstream,a>b" -> {"downstream": "upstream", "b": "a"} (child -> parent)."""
    links = {}
    for pair in (spec or "").split(","):
        if ">" in pair:
            up, down = (p.strip() for p in pair.split(">", 1))
            if up and down:
                links[down] = up
    return links


class Ingestor:
    def __init__(self, db, links: dict | None = None, window_s: int = 180, hold_s: int = 60, clock=None):
        self.db = db
        self.links = links or {}
        self.window = timedelta(seconds=window_s)
        self.hold = timedelta(seconds=hold_s)   # a raised risk is kept at least this long
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._ensure_indexes()

    def _ensure_indexes(self):
        try:
            self.db.readings.create_index([("node", 1), ("ts", 1)])
            self.db.readings.create_index("ts")
            self.db.alerts.create_index("ts")
        except Exception:  # pragma: no cover - index creation is best effort
            log.exception("could not create indexes")

    # ------------------------------------------------------------------ routing
    def handle(self, topic: str, payload: bytes):
        parts = topic.split("/")
        if len(parts) != 3 or parts[0] != "flood":
            return None
        node, kind = parts[1], parts[2]
        try:
            data = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            log.warning("bad JSON on %s", topic)
            return None
        if not isinstance(data, dict):
            return None
        if kind == "telemetry":
            return self.handle_telemetry(node, data)
        if kind == "status":
            return self.handle_status(node, data)
        return None

    # ---------------------------------------------------------------- telemetry
    def handle_telemetry(self, node: str, data: dict) -> dict:
        ts = self.clock()
        reading = clean_telemetry(data)
        reading["node"] = node
        reading["ts"] = ts
        cfg = reading["cfg"]
        level = reading["level_cm"]

        # Trend over the last few minutes (least-squares slope)
        history = self.db.readings.find(
            {"node": node, "ts": {"$gte": ts - self.window}, "level_cm": {"$ne": None}},
            {"ts": 1, "level_cm": 1},
        ).sort("ts", 1)
        points = [((as_utc(h["ts"]) - ts).total_seconds() / 60.0, h["level_cm"]) for h in history]
        if level is not None:
            points.append((0.0, level))
        rate = analytics.rise_rate_cm_per_min(points)
        eta_warn = analytics.eta_minutes(level, cfg["warn_cm"], rate)
        eta_danger = analytics.eta_minutes(level, cfg["danger_cm"], rate)

        # Upstream node (water flows from it to this node)
        upstream = None
        parent = self.links.get(node)
        if parent:
            snap = self.db.nodes.find_one({"_id": parent})
            if snap and snap.get("last_seen") and ts - as_utc(snap["last_seen"]) <= UPSTREAM_MAX_AGE:
                upstream = {"node": parent, "name": snap.get("name"), "risk": snap.get("risk"),
                            "rise_rate_cm_min": snap.get("rise_rate_cm_min")}

        previous = self.db.nodes.find_one({"_id": node}) or {}
        prev_risk = previous.get("risk")
        risk, reasons = analytics.assess_risk(
            level, cfg["warn_cm"], cfg["danger_cm"], rate, eta_danger, bool(reading["raining"]), upstream,
            previous=prev_risk)

        # Debounce: a raised risk is held for a minimum time before it may step down
        since = as_utc(previous.get("risk_since"))
        if (prev_risk not in (None, "unknown") and risk != "unknown"
                and analytics.risk_rank(risk) < analytics.risk_rank(prev_risk)
                and since is not None and ts - since < self.hold):
            hold_left = int((self.hold - (ts - since)).total_seconds())
            reasons = reasons + [f"holding {prev_risk.upper()} for another {hold_left} s before stepping down"]
            risk = prev_risk

        reading.update(rise_rate_cm_min=rate, eta_warn_min=eta_warn, eta_danger_min=eta_danger,
                       risk=risk, reasons=reasons, upstream=parent)
        self.db.readings.insert_one(dict(reading))

        snapshot = {k: v for k, v in reading.items() if k != "_id"}
        snapshot.update(last_seen=ts, online=True,
                        risk_since=ts if risk != prev_risk else (since or ts))
        self.db.nodes.update_one({"_id": node}, {"$set": snapshot}, upsert=True)

        if previous.get("risk") != risk:
            self._alert(node, reading.get("name") or previous.get("name"), "risk",
                        previous.get("risk") or "unknown", risk, level, reasons, ts)
        return reading

    # ------------------------------------------------------------------- status
    def handle_status(self, node: str, data: dict):
        ts = self.clock()
        online = bool(data.get("online"))
        previous = self.db.nodes.find_one({"_id": node}) or {}
        update = {"online": online, "status_ts": ts}
        for key in ("name", "ip", "fw"):
            if isinstance(data.get(key), str):
                update[key] = data[key][:64]
        if online:
            update["last_seen"] = ts
        self.db.nodes.update_one({"_id": node}, {"$set": update}, upsert=True)
        if "online" in previous and previous.get("online") != online:
            self._alert(node, update.get("name") or previous.get("name"), "connection",
                        "online" if previous.get("online") else "offline",
                        "online" if online else "offline", previous.get("level_cm"),
                        ["node reconnected" if online else "node lost connection (MQTT last will)"], ts)
        return update

    def _alert(self, node, name, kind, old, new, level, reasons, ts):
        doc = {"ts": ts, "node": node, "name": name, "type": kind, "from": old, "to": new,
               "level_cm": level, "reasons": reasons}
        self.db.alerts.insert_one(doc)
        log.info("ALERT %s %s: %s -> %s %s", node, kind, old, new, "; ".join(reasons))


def main():  # pragma: no cover - wiring only, exercised in the e2e test
    import paho.mqtt.client as mqtt
    from pymongo import MongoClient

    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db = MongoClient(os.getenv("MONGO_URI", "mongodb://localhost:27017"),
                     tz_aware=True)[os.getenv("MONGO_DB", "floodwatch")]
    ingestor = Ingestor(db, parse_links(os.getenv("NODE_LINKS", "upstream>downstream")),
                        window_s=int(os.getenv("TREND_WINDOW_S", "180")),
                        hold_s=int(os.getenv("RISK_HOLD_S", "60")))

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="floodwatch-ingestor")
    client.username_pw_set(os.getenv("MQTT_USER", "floodcloud"), os.getenv("MQTT_PASS", ""))

    def on_connect(c, userdata, flags, reason_code, properties):
        log.info("MQTT connected (%s)", reason_code)
        c.subscribe([("flood/+/telemetry", 1), ("flood/+/status", 1)])

    def on_message(c, userdata, msg):
        try:
            ingestor.handle(msg.topic, msg.payload)
        except Exception:
            log.exception("failed to handle %s", msg.topic)

    client.on_connect = on_connect
    client.on_message = on_message
    client.reconnect_delay_set(1, 30)
    host, port = os.getenv("MQTT_HOST", "localhost"), int(os.getenv("MQTT_PORT", "1883"))
    log.info("connecting to MQTT %s:%s", host, port)
    client.connect_async(host, port, keepalive=30)
    client.loop_forever(retry_first_connection=True)


if __name__ == "__main__":
    main()

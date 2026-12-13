"""FloodWatch virtual downstream node (software twin of a second monitoring point).

The prototype has one physical NodeMCU, at the upstream point. This service plays
the downstream point in software: it follows the upstream node's real telemetry and
publishes a downstream reading every few seconds, with the same topics, JSON and
edge alarm logic as the firmware, so the cloud and the dashboard treat it like a
real board (its status says it is virtual).

The downstream water level is the upstream level from TWIN_LAG_S seconds ago,
scaled by TWIN_GAIN, as if the water took that long to flow down the drain. Rain,
temperature and humidity are the upstream's current values: the same storm covers
both points. Without fresh upstream data the twin falls back to TWIN_BASE_CM.

Environment
  MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASS  broker login with read access to the source topic
  TWIN_ENABLED     1 (default) runs the twin; 0 leaves it idle, e.g. once a second board is built
  TWIN_SOURCE      node id to follow (default upstream)
  TWIN_NODE        node id to publish as (default downstream)
  TWIN_NAME        display name (default "Downstream drain")
  TWIN_LAG_S       flow delay in seconds (default 90)
  TWIN_GAIN        downstream level / upstream level (default 0.9)
  TWIN_BASE_CM     level with no upstream water on the way (default 1.0)
  TWIN_INTERVAL_S  seconds between readings (default 5)
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass

STATES = ("NORMAL", "WARNING", "DANGER")
DEFAULT_CFG = {"height_cm": 30.0, "warn_cm": 10.0, "danger_cm": 18.0}
HYSTERESIS_CM = 1.0
STALE_S = 60.0          # upstream climate/rain older than this is ignored
FW_TAG = "twin-1.0"
IP_TAG = "virtual node (cloud)"


@dataclass
class Sample:
    ts: float
    level: float | None
    rain_pct: float | None
    rain_raw: float | None
    raining: bool | None
    temp: float | None
    hum: float | None


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if v == v and abs(v) < 1e6 else None   # drop NaN and absurd values


class TwinModel:
    """Pure logic, no MQTT: easy to unit test with a fake clock."""

    def __init__(self, node_id="downstream", name="Downstream drain", lag_s=90.0, gain=0.9,
                 base_cm=1.0, jitter_cm=0.03, cfg=None, rng=None):
        self.node_id, self.name = node_id, name
        # small jitter so the virtual level looks like a sensor, kept well below what could make the
        # ingestor's early rise-rate estimate (few points) cross the 0.5 cm/min "rising fast" rule
        self.lag_s, self.gain, self.base_cm, self.jitter_cm = lag_s, gain, base_cm, jitter_cm
        self.cfg = dict(cfg or DEFAULT_CFG)
        self.samples: deque[Sample] = deque()
        self.state = 0
        self.gate_mode = "auto"
        self.muted_until = 0.0
        self.test_until = 0.0
        self.seq = 0
        self.rng = rng or random.Random()

    # -- input --------------------------------------------------------------
    def add_source(self, ts: float, data: dict) -> None:
        self.samples.append(Sample(ts, _num(data.get("level_cm")), _num(data.get("rain_pct")),
                                   _num(data.get("rain_raw")),
                                   data.get("raining") if isinstance(data.get("raining"), bool) else None,
                                   _num(data.get("temp_c")), _num(data.get("hum_pct"))))
        horizon = ts - self.lag_s - 300            # keep a little more than the flow delay
        while self.samples and self.samples[0].ts < horizon:
            self.samples.popleft()

    def command(self, cmd: dict, now: float) -> bool:
        kind = cmd.get("cmd")
        if kind == "mute":
            try:
                minutes = max(1, min(int(cmd.get("minutes", 10)), 120))
            except (TypeError, ValueError):
                minutes = 10
            self.muted_until = now + 60 * minutes
        elif kind == "unmute":
            self.muted_until = 0.0
        elif kind == "gate":
            value = cmd.get("value")
            self.gate_mode = "open" if value == "open" else "closed" if value in ("close", "closed") else "auto"
        elif kind == "test":
            self.test_until = now + 1
        else:
            return False
        return True

    # -- model --------------------------------------------------------------
    def lagged_level(self, now: float) -> float:
        """Upstream level that left the upstream point lag_s ago, scaled; base level if none."""
        cutoff = now - self.lag_s
        chosen = None
        for s in self.samples:                     # oldest first
            if s.ts > cutoff:
                break
            if s.level is not None:
                chosen = s
        if chosen is None or cutoff - chosen.ts > 120:   # no water on the way, or upstream silent
            return self.base_cm
        return max(self.base_cm, self.gain * chosen.level)

    def latest(self, now: float) -> Sample | None:
        if self.samples and now - self.samples[-1].ts <= STALE_S:
            return self.samples[-1]
        return None

    def edge_state(self, level: float) -> str:
        w, d, s = self.cfg["warn_cm"], self.cfg["danger_cm"], self.state
        if s == 0:
            s = 2 if level >= d else 1 if level >= w else 0
        elif s == 1:
            s = 2 if level >= d else 0 if level < w - HYSTERESIS_CM else 1
        elif level < d - HYSTERESIS_CM:
            s = 1 if level >= w - HYSTERESIS_CM else 0
        self.state = s
        return STATES[s]

    def reading(self, now: float, uptime_s: float) -> dict:
        level = self.lagged_level(now)
        if self.jitter_cm:
            level = max(0.0, level + self.rng.gauss(0, self.jitter_cm))
        level = min(level, self.cfg["height_cm"])
        state = self.edge_state(level)
        gate_closed = self.gate_mode == "closed" or (self.gate_mode == "auto" and state == "DANGER")
        src = self.latest(now)
        self.seq += 1
        height = self.cfg["height_cm"]
        return {
            "node": self.node_id, "name": self.name, "seq": self.seq, "uptime_s": int(uptime_s),
            "distance_cm": round(height - level, 1), "level_cm": round(level, 1),
            "level_pct": round(level / height * 100, 1),
            "rain_raw": src.rain_raw if src else None, "rain_pct": src.rain_pct if src else 0,
            "raining": bool(src.raining) if src and src.raining is not None else False,
            "temp_c": src.temp if src else None, "hum_pct": src.hum if src else None,
            "state": state, "gate": "closed" if gate_closed else "open", "gate_mode": self.gate_mode,
            "muted": now < self.muted_until, "rssi": None, "cfg": dict(self.cfg),
        }


class TwinService:
    def __init__(self, model: TwinModel, source: str, host: str, port: int, user: str, password: str,
                 interval_s: float = 5.0):
        import paho.mqtt.client as mqtt   # imported here so the model can be tested without paho
        self.model, self.source, self.interval_s = model, source, interval_s
        self.start = time.time()
        self.lock = threading.Lock()
        node = model.node_id
        self.t_telemetry, self.t_status, self.t_cmd = (f"flood/{node}/telemetry", f"flood/{node}/status",
                                                       f"flood/{node}/cmd")
        self.t_source = f"flood/{source}/telemetry"
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"twin-{node}-{os.getpid()}")
        self.client.username_pw_set(user, password)
        self.client.will_set(self.t_status, json.dumps({"node": node, "online": False}), qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(1, 30)
        self.host, self.port = host, port

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            logging.warning("broker refused the twin: %s", reason_code)
            return
        m = self.model
        client.publish(self.t_status, json.dumps({"node": m.node_id, "name": m.name, "online": True,
                                                  "ip": IP_TAG, "fw": FW_TAG}), qos=1, retain=True)
        client.subscribe([(self.t_source, 0), (self.t_cmd, 1)])
        logging.info("twin %s following %s", m.node_id, self.source)

    def on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        now = time.time()
        with self.lock:
            if msg.topic == self.t_source:
                self.model.add_source(now, data)
                return
            changed = self.model.command(data, now)
        if changed:
            logging.info("command %s", data)
            self.publish()                          # report the change at once, like the firmware

    def publish(self):
        now = time.time()
        with self.lock:
            payload = self.model.reading(now, now - self.start)
        self.client.publish(self.t_telemetry, json.dumps(payload), qos=0)

    def run(self, stop: threading.Event):
        while not stop.is_set():
            try:
                self.client.connect(self.host, self.port, keepalive=30)
                break
            except OSError as err:
                logging.warning("broker not reachable (%s), retrying in 5 s", err)
                stop.wait(5)
        self.client.loop_start()
        while not stop.is_set():
            if self.client.is_connected():
                self.publish()
            stop.wait(self.interval_s)
        self.client.publish(self.t_status, json.dumps({"node": self.model.node_id, "online": False}),
                            qos=1, retain=True)
        time.sleep(0.3)
        self.client.loop_stop()
        self.client.disconnect()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s twin %(levelname)s %(message)s")
    if os.getenv("TWIN_ENABLED", "1").strip().lower() in ("0", "false", "no", "off"):
        logging.info("TWIN_ENABLED=0: virtual node is off; idling")
        threading.Event().wait()                   # stay up quietly so the container does not restart-loop
    model = TwinModel(node_id=os.getenv("TWIN_NODE", "downstream"),
                      name=os.getenv("TWIN_NAME", "Downstream drain"),
                      lag_s=float(os.getenv("TWIN_LAG_S", "90")),
                      gain=float(os.getenv("TWIN_GAIN", "0.9")),
                      base_cm=float(os.getenv("TWIN_BASE_CM", "1.0")))
    service = TwinService(model, os.getenv("TWIN_SOURCE", "upstream"),
                          os.getenv("MQTT_HOST", "localhost"), int(os.getenv("MQTT_PORT", "1883")),
                          os.getenv("MQTT_USER", "floodcloud"), os.getenv("MQTT_PASS", ""),
                          float(os.getenv("TWIN_INTERVAL_S", "5")))
    service.run(threading.Event())


if __name__ == "__main__":
    main()

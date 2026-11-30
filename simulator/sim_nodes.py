"""FloodWatch node simulator.

Publishes realistic telemetry for an "upstream" and a "downstream" node through
a rain storm, exactly like the NodeMCU firmware does (same topics, same JSON,
same edge alarm logic, same command handling). Use it to test the cloud stack
and the dashboard before the hardware is wired, or alongside one real board.

    pip install paho-mqtt
    python sim_nodes.py --host <VM_IP> --password <NODE_MQTT_PASS>
    python sim_nodes.py --host <VM_IP> --password ... --nodes downstream   # simulate only one node

Scenario (in scenario minutes; --minute-seconds sets how many real seconds one
scenario minute lasts, default 10 s so a whole storm takes about 5 minutes):
  0-2   dry, low water
  2     rain starts
  3-15  upstream drain rises, downstream follows about 3 minutes later
  13    rain stops
  15-30 water recedes
"""

from __future__ import annotations

import argparse
import json
import math
import random
import threading
import time

import paho.mqtt.client as mqtt

CFG = {"height_cm": 30.0, "warn_cm": 10.0, "danger_cm": 18.0}
HYST = 1.0
STATES = ["NORMAL", "WARNING", "DANGER"]


def storm_level(minute: float, lag: float, peak: float) -> float:
    """Water level (cm) for a node `lag` scenario-minutes behind the storm front."""
    m = minute - lag
    base = 3.0
    if m < 3:
        return base
    if m < 15:                                   # rising limb (smooth S-curve)
        x = (m - 3) / 12
        return base + (peak - base) * (0.5 - 0.5 * math.cos(math.pi * x))
    if m < 30:                                   # recession
        x = (m - 15) / 15
        return base + (peak - base) * (1 - x) ** 1.6
    return base


def rain_pct(minute: float) -> int:
    if 2 <= minute < 13:
        return int(55 + 35 * math.sin(math.pi * (minute - 2) / 11))
    return 0


class SimNode:
    def __init__(self, node_id, name, lag, peak, args):
        self.id, self.name, self.lag, self.peak = node_id, name, lag, peak
        self.state = 0
        self.gate_mode = "auto"
        self.muted_until = 0.0
        self.seq = 0
        self.start = time.time()
        self.args = args
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"sim-{node_id}-{random.randint(0, 9999)}")
        self.client.username_pw_set(args.user, args.password)
        self.client.will_set(f"flood/{node_id}/status", json.dumps({"node": node_id, "online": False}), qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message

    # -- MQTT ----------------------------------------------------------------
    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            print(f"[{self.id}] connect failed: {reason_code}")
            return
        print(f"[{self.id}] connected")
        client.publish(f"flood/{self.id}/status",
                       json.dumps({"node": self.id, "name": self.name, "online": True, "ip": "simulator", "fw": "sim"}),
                       qos=1, retain=True)
        client.subscribe(f"flood/{self.id}/cmd", qos=1)

    def on_message(self, client, userdata, msg):
        try:
            cmd = json.loads(msg.payload)
        except ValueError:
            return
        print(f"[{self.id}] command received: {cmd}")
        if cmd.get("cmd") == "mute":
            self.muted_until = time.time() + 60 * int(cmd.get("minutes", 5))
        elif cmd.get("cmd") == "unmute":
            self.muted_until = 0
        elif cmd.get("cmd") == "gate":
            self.gate_mode = {"open": "open", "close": "closed"}.get(cmd.get("value"), "auto")
        self.publish()   # report the change straight away, like the firmware

    # -- simulation ----------------------------------------------------------
    def minute(self):
        return (time.time() - self.start) / self.args.minute_seconds % self.args.cycle_minutes

    def edge_state(self, level):
        w, d = CFG["warn_cm"], CFG["danger_cm"]
        s = self.state
        if s == 0:
            s = 2 if level >= d else 1 if level >= w else 0
        elif s == 1:
            s = 2 if level >= d else 0 if level < w - HYST else 1
        elif level < d - HYST:
            s = 1 if level >= w - HYST else 0
        self.state = s
        return STATES[s]

    def publish(self):
        m = self.minute()
        level = max(0.0, storm_level(m, self.lag, self.peak) + random.gauss(0, 0.25))
        base_rain = rain_pct(m - self.lag * 0.3)
        rain = max(0, min(100, base_rain + random.randint(-4, 4))) if base_rain else random.randint(0, 3)
        state = self.edge_state(level)
        gate_closed = self.gate_mode == "closed" or (self.gate_mode == "auto" and state == "DANGER")
        self.seq += 1
        payload = {
            "node": self.id, "name": self.name, "seq": self.seq, "uptime_s": int(time.time() - self.start),
            "distance_cm": round(CFG["height_cm"] - level, 1), "level_cm": round(level, 1),
            "level_pct": round(level / CFG["height_cm"] * 100, 1),
            "rain_raw": int(1023 - rain * 10.23), "rain_pct": rain, "raining": rain >= 25,
            "temp_c": round(29.5 - 0.15 * rain / 10 + random.gauss(0, 0.1), 1),
            "hum_pct": round(min(99, 72 + rain * 0.25 + random.gauss(0, 0.5)), 1),
            "state": state, "gate": "closed" if gate_closed else "open", "gate_mode": self.gate_mode,
            "muted": time.time() < self.muted_until, "rssi": random.randint(-68, -55), "cfg": CFG,
        }
        self.client.publish(f"flood/{self.id}/telemetry", json.dumps(payload), qos=0)
        if self.args.verbose:
            print(f"[{self.id}] t={m:5.1f}min level={level:5.1f}cm rain={rain:3d}% {state}")

    def run(self, stop: threading.Event):
        self.client.reconnect_delay_set(1, 30)
        while not stop.is_set():
            try:
                self.client.connect(self.args.host, self.args.port, keepalive=30)
                break
            except OSError as err:
                print(f"[{self.id}] broker not reachable ({err}), retrying in 5 s")
                stop.wait(5)
        self.client.loop_start()
        while not stop.is_set():
            self.publish()
            stop.wait(self.args.interval)
        self.client.publish(f"flood/{self.id}/status", json.dumps({"node": self.id, "online": False}), qos=1, retain=True)
        time.sleep(0.3)
        self.client.loop_stop()
        self.client.disconnect()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="localhost")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--user", default="floodnode")
    p.add_argument("--password", default="")
    p.add_argument("--interval", type=float, default=2.0, help="seconds between readings (default 2)")
    p.add_argument("--minute-seconds", type=float, default=10.0, help="real seconds per scenario minute")
    p.add_argument("--cycle-minutes", type=float, default=32.0, help="scenario length before it repeats")
    p.add_argument("--nodes", default="upstream,downstream", help="comma list: upstream,downstream")
    p.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = run until Ctrl+C)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    catalogue = {
        "upstream": ("Upstream drain", 0.0, 22.0),
        "downstream": ("Downstream drain", 3.0, 19.0),
    }
    wanted = [n.strip() for n in args.nodes.split(",") if n.strip() in catalogue]
    nodes = [SimNode(n, *catalogue[n], args) for n in wanted]
    stop = threading.Event()
    threads = [threading.Thread(target=n.run, args=(stop,), daemon=True) for n in nodes]
    for t in threads:
        t.start()
    print(f"Simulating {', '.join(wanted)} -> {args.host}:{args.port}  (Ctrl+C to stop)")
    try:
        if args.duration:
            stop.wait(args.duration)
        else:
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    stop.set()
    for t in threads:
        t.join(timeout=3)


if __name__ == "__main__":
    main()

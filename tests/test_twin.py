"""Unit tests for the virtual downstream node (cloud/ingestor/twin.py)."""

import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cloud", "ingestor"))
from twin import TwinModel  # noqa: E402


def model(**kw):
    kw.setdefault("lag_s", 90)
    kw.setdefault("gain", 0.9)
    kw.setdefault("base_cm", 1.0)
    kw.setdefault("jitter_cm", 0)
    return TwinModel(rng=random.Random(1), **kw)


def feed(m, levels, start=0.0, step=5.0, **extra):
    for i, lvl in enumerate(levels):
        m.add_source(start + i * step, {"level_cm": lvl, **extra})


def test_base_level_without_upstream_data():
    m = model()
    assert m.lagged_level(1000) == 1.0
    r = m.reading(1000, 5)
    assert r["level_cm"] == 1.0 and r["state"] == "NORMAL" and r["temp_c"] is None and r["raining"] is False


def test_water_arrives_after_the_flow_delay():
    m = model()
    feed(m, [2] * 12 + [20] * 30)              # upstream jumps to 20 cm at t = 60 s
    assert m.lagged_level(100) == 1.8          # at t = 100 s the jump left only 40 s ago: still the old water
    assert m.lagged_level(150) == 18.0         # 90 s after the jump: 0.9 x 20 cm has arrived


def test_level_never_drops_below_base():
    m = model(base_cm=1.0)
    feed(m, [0.5] * 40)
    assert m.lagged_level(200) == 1.0


def test_silent_upstream_falls_back_to_base():
    m = model()
    feed(m, [20] * 10)                         # last sample at t = 45 s
    assert m.lagged_level(140) == 18.0
    assert m.lagged_level(400) == 1.0          # upstream silent for minutes: no water on the way


def test_edge_states_hysteresis_and_auto_gate():
    m = model(lag_s=0)
    m.add_source(0, {"level_cm": 12 / 0.9})
    assert m.reading(0, 0)["state"] == "WARNING"
    m.add_source(1, {"level_cm": 20 / 0.9})
    r = m.reading(1, 1)
    assert r["state"] == "DANGER" and r["gate"] == "closed"
    m.add_source(2, {"level_cm": 17.5 / 0.9})  # inside the 1 cm hysteresis band: stays DANGER
    assert m.reading(2, 2)["state"] == "DANGER"
    m.add_source(3, {"level_cm": 16 / 0.9})
    r = m.reading(3, 3)
    assert r["state"] == "WARNING" and r["gate"] == "open"


def test_commands():
    m = model()
    assert m.command({"cmd": "gate", "value": "close"}, 0)
    assert m.reading(0, 0)["gate"] == "closed"
    m.command({"cmd": "gate", "value": "auto"}, 0)
    assert m.reading(0, 0)["gate"] == "open"
    m.command({"cmd": "mute", "minutes": 5}, 100)
    assert m.reading(200, 0)["muted"] is True and m.reading(500, 0)["muted"] is False
    assert not m.command({"cmd": "reboot"}, 0)


def test_rain_and_climate_come_from_fresh_upstream_data_only():
    m = model()
    m.add_source(0, {"level_cm": 3, "rain_pct": 60, "raining": True, "temp_c": 27.5, "hum_pct": 88})
    r = m.reading(10, 10)
    assert r["raining"] is True and r["rain_pct"] == 60 and r["temp_c"] == 27.5
    r = m.reading(200, 200)
    assert r["raining"] is False and r["temp_c"] is None


def test_bad_upstream_values_are_ignored():
    m = model(lag_s=0)
    m.add_source(0, {"level_cm": "a lot", "temp_c": float("nan"), "raining": "yes"})
    r = m.reading(0, 0)
    assert r["level_cm"] == 1.0 and r["temp_c"] is None and r["raining"] is False


def test_payload_matches_the_firmware_fields():
    m = model()
    r = m.reading(0, 0)
    for key in ("node", "name", "seq", "uptime_s", "distance_cm", "level_cm", "level_pct", "rain_raw", "rain_pct",
                "raining", "temp_c", "hum_pct", "state", "gate", "gate_mode", "muted", "rssi", "cfg"):
        assert key in r
    assert r["distance_cm"] == 29.0 and r["level_pct"] == round(1 / 30 * 100, 1)


def test_default_jitter_never_looks_like_a_fast_rise():
    """A flat virtual level must not trip the ingestor's 0.5 cm/min "rising fast" rule, even early on."""
    from analytics import rise_rate_cm_per_min
    worst = 0.0
    for seed in range(300):
        m = TwinModel(rng=random.Random(seed))           # default jitter
        pts = []
        for i in range(36):
            pts.append((i * 5 / 60, m.reading(i * 5.0, i * 5.0)["level_cm"]))
            rate = rise_rate_cm_per_min(pts)
            if rate is not None:
                worst = max(worst, rate)
    assert worst < 0.4

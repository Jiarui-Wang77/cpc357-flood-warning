"""Flood analytics used by the ingestor.

Pure functions (no I/O) so they are easy to unit-test and to explain in the report:

* rise_rate_cm_per_min - least-squares slope of the recent water level
* eta_minutes          - when the level will reach a threshold at that rate
* assess_risk          - combines level, trend, rain and the upstream node into one risk level
"""

from __future__ import annotations

RISK_ORDER = ["unknown", "normal", "watch", "warning", "danger"]


def risk_rank(risk: str | None) -> int:
    return RISK_ORDER.index(risk) if risk in RISK_ORDER else 0


def rise_rate_cm_per_min(points, min_points: int = 4, min_span_min: float = 0.5):
    """Least-squares slope of (time_in_minutes, level_cm) points.

    Returns cm per minute (positive = rising) or None when there is not enough
    data. Using a regression over a window instead of the last two samples makes
    the trend robust to ripples and sensor noise.
    """
    pts = [(float(t), float(y)) for t, y in points if t is not None and y is not None]
    if len(pts) < min_points:
        return None
    times = [t for t, _ in pts]
    if max(times) - min(times) < min_span_min:
        return None
    n = len(pts)
    mean_t = sum(times) / n
    mean_y = sum(y for _, y in pts) / n
    sxx = sum((t - mean_t) ** 2 for t in times)
    if sxx == 0:
        return None
    sxy = sum((t - mean_t) * (y - mean_y) for t, y in pts)
    return round(sxy / sxx, 3)


def eta_minutes(level, target, rate, min_rate: float = 0.05, horizon_min: float = 120.0):
    """Minutes until `level` reaches `target` at `rate` cm/min.

    0 if already there, None if not rising (or too slowly) or beyond the horizon.
    """
    if level is None or target is None:
        return None
    if level >= target:
        return 0.0
    if rate is None or rate < min_rate:
        return None
    eta = (target - level) / rate
    return round(eta, 1) if eta <= horizon_min else None


def assess_risk(
    level,
    warn,
    danger,
    rate=None,
    eta_danger=None,
    raining=False,
    upstream=None,
    previous=None,
    hysteresis_cm: float = 1.0,
    eta_alert_min: float = 10.0,
    fast_rise_cm_min: float = 0.5,
):
    """Return (risk, reasons).

    risk is one of: unknown, normal, watch, warning, danger.
      danger  - level at or above the danger threshold
      warning - level above warning, OR predicted to hit danger within eta_alert_min,
                OR the upstream node is already at danger
      watch   - rain detected, fast rise, or upstream at warning
      normal  - none of the above
    `upstream` is the latest snapshot of the upstream node (dict with "risk",
    "rise_rate_cm_min", "name") or None.
    `previous` is this node's last risk: once a level threshold is crossed the
    level must fall `hysteresis_cm` below it before the risk steps down, so ripples
    around a threshold do not make the alarm flap.
    """
    if level is None:
        return "unknown", ["no valid water-level reading"]

    candidates = [("normal", None)]
    if level >= danger:
        candidates.append(("danger", f"water level {level:.1f} cm is at or above the danger level ({danger:g} cm)"))
    elif previous == "danger" and level >= danger - hysteresis_cm:
        candidates.append(("danger", f"water level {level:.1f} cm has not yet dropped {hysteresis_cm:g} cm below the danger level"))
    elif level >= warn:
        candidates.append(("warning", f"water level {level:.1f} cm is above the warning level ({warn:g} cm)"))
    elif previous in ("warning", "danger") and level >= warn - hysteresis_cm:
        candidates.append(("warning", f"water level {level:.1f} cm has not yet dropped {hysteresis_cm:g} cm below the warning level"))

    if eta_danger is not None and 0 < eta_danger <= eta_alert_min:
        when = "in under 1 min" if eta_danger < 1 else f"in about {eta_danger:.0f} min"
        candidates.append(("warning", f"predicted to reach the danger level {when}"))

    if rate is not None and rate >= fast_rise_cm_min:
        candidates.append(("watch", f"water rising fast ({rate:.2f} cm/min)"))

    if raining:
        candidates.append(("watch", "rain detected at this node"))

    if upstream:
        up_risk = upstream.get("risk")
        up_name = upstream.get("name") or upstream.get("node") or "upstream node"
        if up_risk == "danger":
            candidates.append(("warning", f"{up_name} is at DANGER, water is heading downstream"))
        elif up_risk == "warning":
            candidates.append(("watch", f"{up_name} is at WARNING"))

    risk = max((c[0] for c in candidates), key=risk_rank)
    reasons = [why for r, why in sorted(candidates, key=lambda c: -risk_rank(c[0])) if why]
    return risk, reasons

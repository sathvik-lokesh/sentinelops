"""
Rule-based anomaly detector.

Deterministic safety net that turns a per-pod metric snapshot into structured
verdicts. Always runs (no API key, no network beyond Prometheus) and acts as the
fallback whenever the AI layer is disabled or fails. Thresholds are env-tunable.

A verdict is a plain dict (JSON-friendly), shape:
    {
      "pod": str,
      "anomaly": bool,
      "type": "healthy|error_spike|latency_degradation|overload|traffic_flood|pod_down",
      "severity": "ok|warning|critical",
      "action": "none|restart|scale_out|rollback",
      "reason": str,
      "metrics": {...},          # the snapshot row that produced it
      "source": "rules",
    }
The `action` field is the contract M4's operator will consume.
"""
import os


def _f(name, default):
    """Read a float threshold from the environment with a fallback."""
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Tunable thresholds (override via env on the deployment).
ERR_RATIO_WARN = _f("ERR_RATIO_WARN", 0.10)   # 10% of requests erroring
ERR_RATIO_CRIT = _f("ERR_RATIO_CRIT", 0.25)   # 25% -> almost certainly a bad rollout
LATENCY_WARN = _f("LATENCY_WARN", 0.15)       # seconds; baseline /work is ~0.05s
LATENCY_CRIT = _f("LATENCY_CRIT", 0.40)
INFLIGHT_CRIT = _f("INFLIGHT_CRIT", 30.0)     # sustained concurrent requests
FLOOD_REQ_RATE = _f("FLOOD_REQ_RATE", 80.0)   # req/s that looks like a flood


def _verdict(pod, atype, severity, action, reason, metrics):
    return {
        "pod": pod,
        "anomaly": severity != "ok",
        "type": atype,
        "severity": severity,
        "action": action,
        "reason": reason,
        "metrics": {k: round(v, 4) for k, v in metrics.items()},
        "source": "rules",
    }


def detect(snapshot):
    """Return one verdict per pod. Checks run in priority order; first hit wins."""
    verdicts = []
    for pod, m in sorted(snapshot.items()):
        if m.get("up", 1.0) < 1.0:
            verdicts.append(_verdict(
                pod, "pod_down", "critical", "restart",
                "Pod is not reporting up (scrape target down).", m))
            continue

        ratio = m.get("err_ratio", 0.0)
        if ratio >= ERR_RATIO_CRIT:
            verdicts.append(_verdict(
                pod, "error_spike", "critical", "rollback",
                f"Error ratio {ratio:.0%} exceeds critical {ERR_RATIO_CRIT:.0%} "
                f"— likely a bad deploy.", m))
            continue
        if ratio >= ERR_RATIO_WARN:
            verdicts.append(_verdict(
                pod, "error_spike", "warning", "none",
                f"Error ratio {ratio:.0%} above warning {ERR_RATIO_WARN:.0%}.", m))
            continue

        lat = m.get("latency", 0.0)
        if lat >= LATENCY_CRIT:
            verdicts.append(_verdict(
                pod, "latency_degradation", "critical", "scale_out",
                f"Avg latency {lat:.3f}s exceeds critical {LATENCY_CRIT:.3f}s.", m))
            continue

        if m.get("inflight", 0.0) >= INFLIGHT_CRIT:
            verdicts.append(_verdict(
                pod, "overload", "critical", "scale_out",
                f"In-flight {m['inflight']:.0f} at/above {INFLIGHT_CRIT:.0f} "
                f"— pod is saturated.", m))
            continue

        if m.get("req_rate", 0.0) >= FLOOD_REQ_RATE:
            verdicts.append(_verdict(
                pod, "traffic_flood", "warning", "scale_out",
                f"Request rate {m['req_rate']:.0f}/s looks like a flood "
                f"(>= {FLOOD_REQ_RATE:.0f}/s).", m))
            continue

        if lat >= LATENCY_WARN:
            verdicts.append(_verdict(
                pod, "latency_degradation", "warning", "none",
                f"Avg latency {lat:.3f}s above warning {LATENCY_WARN:.3f}s.", m))
            continue

        verdicts.append(_verdict(pod, "healthy", "ok", "none", "Within normal bounds.", m))
    return verdicts

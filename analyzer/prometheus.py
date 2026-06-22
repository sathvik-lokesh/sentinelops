"""
Tiny Prometheus query client (stdlib only).

Queries the Prometheus HTTP API and merges several per-pod expressions into a
single snapshot keyed by pod name. No third-party deps — keeps the image small,
consistent with the target app.
"""
import json
import os
import urllib.parse
import urllib.request

PROM_URL = os.environ.get(
    "PROM_URL", "http://prometheus.monitoring.svc.cluster.local:9090"
)

# PromQL expressions we evaluate every poll. Each returns a vector keyed by pod.
# We use the `pod` label that Prometheus' service discovery attaches (the app's
# own pod label is preserved as `exported_pod`, which we ignore here).
QUERIES = {
    "req_rate": 'sum(rate(sentinel_requests_total[1m])) by (pod)',
    "err_rate": 'sum(rate(sentinel_errors_total[1m])) by (pod)',
    "inflight": 'sum(sentinel_inflight) by (pod)',
    "latency": (
        'sum(rate(sentinel_latency_sum_seconds[1m])) by (pod) '
        '/ clamp_min(sum(rate(sentinel_requests_total[1m])) by (pod), 0.001)'
    ),
    "up": 'up{app="target"}',
}


def _query(expr, timeout=5):
    """Run a single instant query, returning the list of {metric, value} results."""
    url = PROM_URL.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode())
    if payload.get("status") != "success":
        raise RuntimeError(f"prometheus query failed: {payload}")
    return payload["data"]["result"]


def snapshot():
    """
    Evaluate all QUERIES and merge into {pod_name: {req_rate, err_rate, ...}}.

    Pods missing from a given vector default that field to 0.0. The `up` series
    is a gauge (1/0) rather than a rate; everything else is a float.
    """
    pods = {}
    for field, expr in QUERIES.items():
        for series in _query(expr):
            pod = series["metric"].get("pod")
            if not pod:
                continue
            value = float(series["value"][1])
            pods.setdefault(pod, {})[field] = value

    # Fill defaults so downstream code never KeyErrors.
    for metrics in pods.values():
        for field in QUERIES:
            metrics.setdefault(field, 0.0)
        # Convenience derived feature: error ratio (errors / requests).
        req = metrics["req_rate"]
        metrics["err_ratio"] = (metrics["err_rate"] / req) if req > 0.01 else 0.0
    return pods

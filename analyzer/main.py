"""
SentinelOps analyzer (M3).

Polls Prometheus on an interval, classifies each target pod (AI layer if enabled,
deterministic rules otherwise), logs verdicts, and exposes them for humans and for
M4's self-healing operator:

  GET /health    -> liveness/readiness
  GET /verdicts  -> JSON: latest verdicts + recent history (ring buffer)
  GET /metrics   -> Prometheus text: analyzer's own metrics, incl.
                    sentinel_analyzer_anomaly{pod,type} (the M4 handoff signal)

stdlib only, to match the target app.
"""
import json
import os
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ai
import detector
import prometheus

PORT = int(os.environ.get("PORT", "8080"))
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "10"))
HISTORY_MAX = int(os.environ.get("HISTORY_MAX", "100"))

_lock = threading.Lock()
_state = {
    "latest": [],            # verdicts from the most recent poll
    "history": deque(maxlen=HISTORY_MAX),
    "polls_total": 0,
    "anomalies_total": 0,
    "last_poll_ok": False,
    "last_error": "",
}


def _poll_once():
    """One analysis cycle: snapshot -> AI-or-rules -> store + log."""
    snap = prometheus.snapshot()
    verdicts = ai.analyze(snap) or detector.detect(snap)
    anomalies = [v for v in verdicts if v["anomaly"]]
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for v in verdicts:
        v["ts"] = ts

    with _lock:
        _state["latest"] = verdicts
        _state["polls_total"] += 1
        _state["anomalies_total"] += len(anomalies)
        _state["last_poll_ok"] = True
        _state["last_error"] = ""
        for v in anomalies:
            _state["history"].append(v)

    src = verdicts[0]["source"] if verdicts else "rules"
    if anomalies:
        for v in anomalies:
            print(f"[analyzer:{src}] ANOMALY pod={v['pod']} type={v['type']} "
                  f"severity={v['severity']} action={v['action']} :: {v['reason']}")
    else:
        print(f"[analyzer:{src}] all {len(verdicts)} pod(s) healthy")


def _poll_loop():
    while True:
        try:
            _poll_once()
        except Exception as exc:  # noqa: BLE001 — keep the loop alive
            with _lock:
                _state["last_poll_ok"] = False
                _state["last_error"] = str(exc)
            print(f"[analyzer] poll failed: {exc}")
        time.sleep(POLL_INTERVAL)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # quiet; we emit our own verdict logs

    def _send(self, code, body, ctype="text/plain"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, "ok")
            return
        if self.path == "/verdicts":
            with _lock:
                payload = {
                    "ai_enabled": ai.available(),
                    "last_poll_ok": _state["last_poll_ok"],
                    "last_error": _state["last_error"],
                    "latest": _state["latest"],
                    "history": list(_state["history"]),
                }
            self._send(200, json.dumps(payload, indent=2), "application/json")
            return
        if self.path == "/metrics":
            self._send(200, _render_metrics())
            return
        self._send(404, "not found\n")


def _render_metrics():
    with _lock:
        latest = list(_state["latest"])
        polls = _state["polls_total"]
        anomalies = _state["anomalies_total"]
        ok = _state["last_poll_ok"]
    lines = [
        "# HELP sentinel_analyzer_polls_total Prometheus polls performed.",
        "# TYPE sentinel_analyzer_polls_total counter",
        f"sentinel_analyzer_polls_total {polls}",
        "# HELP sentinel_analyzer_anomalies_total Anomaly verdicts emitted.",
        "# TYPE sentinel_analyzer_anomalies_total counter",
        f"sentinel_analyzer_anomalies_total {anomalies}",
        "# HELP sentinel_analyzer_last_poll_ok Whether the last poll succeeded.",
        "# TYPE sentinel_analyzer_last_poll_ok gauge",
        f"sentinel_analyzer_last_poll_ok {1 if ok else 0}",
        "# HELP sentinel_analyzer_ai_enabled Whether the AI layer is active.",
        "# TYPE sentinel_analyzer_ai_enabled gauge",
        f"sentinel_analyzer_ai_enabled {1 if ai.available() else 0}",
        # Per-pod current anomaly signal — this is what the M4 operator watches.
        "# HELP sentinel_analyzer_anomaly Current anomaly per pod/type (1=firing).",
        "# TYPE sentinel_analyzer_anomaly gauge",
    ]
    for v in latest:
        firing = 1 if v["anomaly"] else 0
        lines.append(
            f'sentinel_analyzer_anomaly{{pod="{v["pod"]}",type="{v["type"]}",'
            f'severity="{v["severity"]}",action="{v["action"]}"}} {firing}'
        )
    return "\n".join(lines) + "\n"


def main():
    print(f"[analyzer] starting: poll every {POLL_INTERVAL}s, "
          f"AI {'ON' if ai.available() else 'OFF (rules only)'}, "
          f"prometheus={prometheus.PROM_URL}")
    threading.Thread(target=_poll_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()

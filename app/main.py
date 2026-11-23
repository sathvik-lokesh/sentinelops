"""
SentinelOps target service.

A deliberately simple HTTP service that we will later "attack" and auto-defend.
It exposes:
  GET /          -> normal app response
  GET /work      -> simulates CPU work (used to trigger load/anomalies)
  GET /health    -> liveness/readiness probe
  GET /metrics   -> Prometheus text format (requests, errors, in-flight, latency)
  GET /chaos     -> fault injection, only when CHAOS_ENABLED=true (see _chaos below)

No third-party deps on purpose: keeps the Docker image tiny and the RAM low.
"""
import os
import random
import time
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

POD_NAME = os.environ.get("POD_NAME", os.uname().nodename)
PORT = int(os.environ.get("PORT", "8080"))
CHAOS_ENABLED = os.environ.get("CHAOS_ENABLED", "false").lower() == "true"

# Fault injection state, changed at runtime through /chaos so incidents can be
# recorded without a redeploy. Each mode stands for one real root cause:
#   errors -> a bad release: `level` = fraction of /work calls that return 500
#   slow   -> a slow dependency: `level` = extra milliseconds per /work call
#   hang   -> a stuck dependency: `level` = seconds each /work call blocks
#   down   -> broken pod: /metrics answers 503, so Prometheus marks it down
CHAOS_MODES = {"off", "errors", "slow", "hang", "down"}
_chaos = {"mode": "off", "level": 0.0}

# --- in-memory metrics (thread-safe enough for our scale) ---
_lock = threading.Lock()
_metrics = {
    "requests_total": 0,
    "errors_total": 0,
    "work_total": 0,
    "inflight": 0,
    "latency_sum_seconds": 0.0,
}


def _inc(key, amount=1):
    with _lock:
        _metrics[key] += amount


class Handler(BaseHTTPRequestHandler):
    # silence default noisy logging; we emit our own one-liner
    def log_message(self, fmt, *args):
        print(f"[{POD_NAME}] {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}")

    def _send(self, code, body, content_type="text/plain"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        start = time.time()
        _inc("inflight")
        try:
            if self.path == "/health":
                self._send(200, "ok")
                return
            if self.path == "/metrics":
                if _chaos["mode"] == "down":
                    self._send(503, "metrics unavailable (chaos: down)\n")
                    return
                self._send(200, self._render_metrics())
                return
            if self.path.startswith("/chaos"):
                self._handle_chaos()
                return

            _inc("requests_total")

            if self.path.startswith("/work"):
                # simulate CPU-bound work; attackers hammer this to create load
                _inc("work_total")
                mode, level = _chaos["mode"], _chaos["level"]
                if mode == "errors" and random.random() < level:
                    _inc("errors_total")
                    self._send(500, "injected failure\n")
                    return
                if mode == "slow":
                    time.sleep(level / 1000.0)
                elif mode == "hang":
                    time.sleep(level)
                spin = 0
                deadline = time.time() + 0.05  # 50ms of busy work
                while time.time() < deadline:
                    spin += 1
                self._send(200, f"worked {spin} cycles on {POD_NAME}\n")
                return

            if self.path == "/" or self.path.startswith("/app"):
                self._send(200, f"SentinelOps target service alive on {POD_NAME}\n")
                return

            _inc("errors_total")
            self._send(404, "not found\n")
        except Exception as exc:  # noqa: BLE001
            _inc("errors_total")
            self._send(500, f"error: {exc}\n")
        finally:
            with _lock:
                _metrics["inflight"] -= 1
                _metrics["latency_sum_seconds"] += time.time() - start

    def _handle_chaos(self):
        """GET /chaos?mode=errors&level=0.3  (no query = show current state)."""
        if not CHAOS_ENABLED:
            self._send(403, "chaos disabled (set CHAOS_ENABLED=true)\n")
            return
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if "mode" in query:
            mode = query["mode"][0]
            try:
                level = float(query.get("level", ["0"])[0])
            except ValueError:
                level = -1.0
            if mode not in CHAOS_MODES or level < 0:
                self._send(400, f"bad chaos request: mode={mode} level={level}\n")
                return
            _chaos["level"] = level
            _chaos["mode"] = mode
            print(f"[{POD_NAME}] chaos set: mode={mode} level={level}")
        self._send(200, f"mode={_chaos['mode']} level={_chaos['level']}\n")

    def _render_metrics(self):
        with _lock:
            m = dict(_metrics)
        lines = [
            "# HELP sentinel_requests_total Total app requests served.",
            "# TYPE sentinel_requests_total counter",
            f'sentinel_requests_total{{pod="{POD_NAME}"}} {m["requests_total"]}',
            "# HELP sentinel_errors_total Total errored requests.",
            "# TYPE sentinel_errors_total counter",
            f'sentinel_errors_total{{pod="{POD_NAME}"}} {m["errors_total"]}',
            "# HELP sentinel_work_total Total /work calls (CPU work).",
            "# TYPE sentinel_work_total counter",
            f'sentinel_work_total{{pod="{POD_NAME}"}} {m["work_total"]}',
            "# HELP sentinel_inflight Current in-flight requests.",
            "# TYPE sentinel_inflight gauge",
            f'sentinel_inflight{{pod="{POD_NAME}"}} {m["inflight"]}',
            "# HELP sentinel_latency_sum_seconds Cumulative request latency.",
            "# TYPE sentinel_latency_sum_seconds counter",
            f'sentinel_latency_sum_seconds{{pod="{POD_NAME}"}} {m["latency_sum_seconds"]:.6f}',
        ]
        return "\n".join(lines) + "\n"


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[{POD_NAME}] SentinelOps target listening on :{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()

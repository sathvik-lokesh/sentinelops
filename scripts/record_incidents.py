"""
Record labelled incidents from the live cluster for the eval gate.

For each scenario: set the load level, inject one fault into one target pod
through its /chaos endpoint, wait for the 1-minute rate windows to fill, then
take a few Prometheus snapshots (via the analyzer pod, which already has the
query client). The label is the fault that was injected, not what any analyzer
says, so the rules engine gets no say in its own ground truth.

Truth per pod:
  off -> healthy               errors -> error_spike (a bad release)
  slow -> latency_degradation  hang -> overload (a stuck dependency)
  down -> pod_down             flood (no fault, heavy load) -> traffic_flood, every pod
The flood is cheap requests to `/` from k8s/loadgen.yaml's floodgen on top of the
normal /work load (see that file for why /work alone can't make a flood).
Pods without a fault are labelled healthy.

Needs: `make up monitor analyzer` done, and `kubectl apply -f k8s/loadgen.yaml`.
Run:   python3 scripts/record_incidents.py --reps 2          (about 70 minutes)
       KUBECTL="kubectl" python3 scripts/record_incidents.py   (non-k3s clusters)
Output is appended to eval/incidents/recorded.jsonl; re-running skips scenario
ids already present, so an interrupted run resumes.
"""
import argparse
import json
import os
import shlex
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NS = "sentinelops"
KUBECTL = shlex.split(os.environ.get("KUBECTL", "sudo k3s kubectl"))

TRUTH = {"off": "healthy", "errors": "error_spike", "slow": "latency_degradation",
         "hang": "overload", "down": "pod_down"}

# (name, fault mode, level, loadgen replicas). Mild levels on purpose: an eval
# set only the obvious cases would pass tells nothing.
SCENARIOS = [
    ("healthy-light", "off", 0, 2),
    ("healthy-busy", "off", 0, 5),
    ("errors-05", "errors", 0.05, 3),
    ("errors-15", "errors", 0.15, 3),
    ("errors-40", "errors", 0.40, 3),
    ("slow-100ms", "slow", 100, 3),
    ("slow-300ms", "slow", 300, 3),
    ("slow-600ms", "slow", 600, 3),
    ("hang-2s", "hang", 2, 6),
    ("hang-5s", "hang", 5, 6),
    ("down", "down", 0, 3),
    ("flood", "flood", 0, 3),  # + FLOOD_REPLICAS floodgen pods
]


def kubectl(*args, check=True):
    out = subprocess.run(KUBECTL + list(args), capture_output=True, text=True)
    if check and out.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout


def target_pods():
    out = kubectl("-n", NS, "get", "pods", "-l", "app=target",
                  "--field-selector=status.phase=Running",
                  "-o", "jsonpath={.items[*].metadata.name}")
    return sorted(out.split())


def set_chaos(pod, mode, level):
    url = f"http://127.0.0.1:8080/chaos?mode={mode}&level={level}"
    kubectl("-n", NS, "exec", pod, "--", "python", "-c",
            f"import urllib.request;print(urllib.request.urlopen('{url}').read().decode())")


FLOOD_REPLICAS = 3  # ~130 req/s per target pod, threshold is 80


def set_load(replicas, flood=0):
    kubectl("-n", NS, "scale", "deployment/loadgen", f"--replicas={replicas}")
    kubectl("-n", NS, "scale", "deployment/floodgen", f"--replicas={flood}")


def snapshot():
    code = "import json,prometheus;print(json.dumps(prometheus.snapshot()))"
    return json.loads(kubectl("-n", NS, "exec", "deploy/analyzer", "--", "python", "-c", code))


def done_ids(path):
    if not os.path.exists(path):
        return set()
    with open(path) as fh:
        return {json.loads(l)["scenario"] for l in fh if l.strip()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--settle", type=int, default=75, help="seconds before first snapshot")
    ap.add_argument("--snaps", type=int, default=3)
    ap.add_argument("--gap", type=int, default=15, help="seconds between snapshots")
    ap.add_argument("--cooldown", type=int, default=60)
    ap.add_argument("--only", help="comma-separated scenario names")
    ap.add_argument("--out", default=os.path.join(ROOT, "eval", "incidents", "recorded.jsonl"))
    args = ap.parse_args()

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    done = done_ids(args.out)
    wanted = set(args.only.split(",")) if args.only else None
    pods = target_pods()
    if len(pods) < 2:
        sys.exit(f"need >= 2 running target pods, found {pods}")
    print(f"target pods: {pods}; already recorded: {len(done)} scenario runs")

    try:
        for rep in range(args.reps):
            for i, (name, mode, level, load) in enumerate(SCENARIOS):
                sid = f"{name}-r{rep}"
                if sid in done or (wanted and name not in wanted):
                    continue
                pods = target_pods()
                victim = pods[(i + rep) % len(pods)]  # alternate which pod is hit
                for p in pods:
                    set_chaos(p, "off", 0)
                flood = FLOOD_REPLICAS if mode == "flood" else 0
                set_load(load, flood)
                if mode not in ("off", "flood"):
                    set_chaos(victim, mode, level)
                print(f"[{time.strftime('%H:%M:%S')}] {sid}: {mode} level={level} "
                      f"on {victim}, load={load}; settling {args.settle}s", flush=True)
                time.sleep(args.settle)

                rows = []
                for k in range(args.snaps):
                    snap = {p: m for p, m in snapshot().items() if p in pods}
                    if mode == "flood":
                        truth = {p: "traffic_flood" for p in pods}
                    else:
                        truth = {p: (TRUTH[mode] if p == victim else "healthy") for p in pods}
                    rows.append({
                        "id": f"{sid}-s{k}", "scenario": sid,
                        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "fault": {"mode": mode, "level": level, "pod": victim, "load": load,
                                  "flood_replicas": flood},
                        "snapshot": snap, "truth": truth,
                    })
                    if k < args.snaps - 1:
                        time.sleep(args.gap)
                with open(args.out, "a") as fh:  # whole scenario or nothing
                    for r in rows:
                        fh.write(json.dumps(r, sort_keys=True) + "\n")
                print(f"  saved {len(rows)} snapshots", flush=True)

                for p in pods:
                    set_chaos(p, "off", 0)
                set_load(0)
                time.sleep(args.cooldown)
    finally:
        for p in target_pods():
            try:
                set_chaos(p, "off", 0)
            except RuntimeError:
                pass
        set_load(0)
        print("chaos off, load 0")


if __name__ == "__main__":
    main()

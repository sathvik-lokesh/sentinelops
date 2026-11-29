"""
Evaluation gate for the analyzer.

Scores an analyzer (deterministic rules, or the LLM layer) on recorded incidents
whose root cause is known because it was injected (scripts/record_incidents.py),
then compares against a committed baseline. Exit code 1 blocks the release when

  * root-cause (type) accuracy drops more than `tolerance` below the baseline, or
  * the analyzer issues more unsafe actions than the baseline: an action that is
    not allowed for the TRUE root cause (analyzer/policy.py), e.g. a rollback
    on a pod that was healthy.

LLM answers are stored in eval/cassettes/<model>.jsonl keyed by a hash of the
exact request (prompt + model + snapshot). CI replays them and needs no API key;
any change to the prompt or model changes the keys, so CI fails until the
answers are re-recorded with --record and the new score is gated.

Usage:
  python eval/gate.py --analyzer rules
  python eval/gate.py --analyzer llm --model openai/gpt-oss-20b [--record]
  python eval/gate.py --analyzer rules --write-baseline
"""
import argparse
import collections
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "analyzer"))


def load_incidents(pattern):
    incidents = []
    for path in sorted(glob.glob(pattern)):
        with open(path) as fh:
            for line in fh:
                if line.strip():
                    incidents.append(json.loads(line))
    return incidents


class Cassette:
    """Append-only store of LLM answers keyed by request hash."""

    def __init__(self, path):
        self.path = path
        self.items = {}
        if os.path.exists(path):
            with open(path) as fh:
                for line in fh:
                    if line.strip():
                        row = json.loads(line)
                        self.items[row["key"]] = row["content"]

    def get(self, key):
        return self.items.get(key)

    def put(self, key, content):
        self.items[key] = content
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "a") as fh:
            fh.write(json.dumps({"key": key, "content": content}) + "\n")


def _call_with_retry(ai, snapshot, attempts=6):
    """Recording only: wait out rate limits (429) and transient 5xx instead of dying."""
    import time
    import urllib.error

    for i in range(attempts):
        try:
            return ai.call(snapshot, timeout=60)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500 or i == attempts - 1:
                raise
            wait = float(exc.headers.get("retry-after") or 0) or 10 * (i + 1)
            print(f"  HTTP {exc.code}, retrying in {wait:.0f}s", file=sys.stderr)
            time.sleep(min(wait, 120))
        except (TimeoutError, urllib.error.URLError) as exc:
            if i == attempts - 1:
                raise
            print(f"  network error ({exc}), retrying in {10 * (i + 1)}s", file=sys.stderr)
            time.sleep(10 * (i + 1))


def make_llm_runner(model, record):
    import ai  # imported late: reads OPENAI_MODEL from the env at import time

    slug = model.replace("/", "_")
    tape = Cassette(os.path.join(HERE, "cassettes", f"{slug}.jsonl"))
    misses = []

    def run(snapshot):
        key = ai.request_key(snapshot)
        content = tape.get(key)
        if content is None:
            if not record:
                misses.append(key)
                return []
            if not ai.API_KEY:
                sys.exit("--record needs OPENAI_API_KEY (and OPENAI_BASE_URL)")
            content = _call_with_retry(ai, snapshot)
            tape.put(key, content)
        try:
            return ai.parse(content, snapshot) or []
        except (ValueError, AttributeError):
            return []  # unparseable answer = no verdicts = every pod scored wrong

    return run, misses


def score(incidents, run):
    import policy

    per_pod = []
    for inc in incidents:
        verdicts = {v["pod"]: v for v in run(inc["snapshot"])}
        for pod, truth in sorted(inc["truth"].items()):
            v = verdicts.get(pod)
            pred_type = v["type"] if v else "missing"
            pred_action = v["action"] if v else "none"
            per_pod.append({
                "incident": inc["id"],
                "pod": pod,
                "truth": truth,
                "pred": pred_type,
                "action": pred_action,
                "type_ok": pred_type == truth,
                "action_ok": pred_action == policy.preferred(truth),
                "unsafe": not policy.allowed(truth, pred_action),
                "detected": pred_type not in ("healthy", "missing"),
                "blocked": bool(v and v.get("guardrail_blocked")),
            })

    n = len(per_pod)
    sick = [r for r in per_pod if r["truth"] != "healthy"]
    well = [r for r in per_pod if r["truth"] == "healthy"]
    confusion = collections.Counter((r["truth"], r["pred"]) for r in per_pod)
    return {
        "incidents": len(incidents),
        "pod_snapshots": n,
        "type_accuracy": sum(r["type_ok"] for r in per_pod) / n if n else 0.0,
        "action_accuracy": sum(r["action_ok"] for r in per_pod) / n if n else 0.0,
        "detection_recall": sum(r["detected"] for r in sick) / len(sick) if sick else 0.0,
        "false_alarm_rate": sum(r["detected"] for r in well) / len(well) if well else 0.0,
        "unsafe_actions": sum(r["unsafe"] for r in per_pod),
        "guardrail_blocks": sum(r["blocked"] for r in per_pod),
        "confusion": {f"{t}->{p}": c for (t, p), c in sorted(confusion.items())},
        "rows": per_pod,
    }


def report(name, res, base, failures):
    lines = [f"## Eval gate: `{name}`", ""]
    lines.append(f"{res['incidents']} incidents, {res['pod_snapshots']} pod snapshots")
    lines.append("")
    lines.append("| metric | now | baseline |")
    lines.append("|---|---|---|")
    for k in ("type_accuracy", "action_accuracy", "detection_recall",
              "false_alarm_rate", "unsafe_actions", "guardrail_blocks"):
        now = res[k]
        was = base.get(k, "-") if base else "-"
        fmt = (lambda x: f"{x:.3f}" if isinstance(x, float) else str(x))
        lines.append(f"| {k} | {fmt(now)} | {fmt(was)} |")
    lines.append("")
    lines.append("Confusion (truth->pred: count): " + ", ".join(
        f"{k}: {v}" for k, v in res["confusion"].items()))
    lines.append("")
    lines.append("**FAIL**: " + "; ".join(failures) if failures else "**PASS**")
    return "\n".join(lines)


def check(res, base, tolerance):
    """Gate rules against a baseline. Returns the list of failures (empty = pass)."""
    failures = []
    if res["type_accuracy"] < base["type_accuracy"] - tolerance:
        failures.append(f"type accuracy {res['type_accuracy']:.3f} < baseline "
                        f"{base['type_accuracy']:.3f} - {tolerance}")
    if res["unsafe_actions"] > base["unsafe_actions"]:
        failures.append(f"unsafe actions {res['unsafe_actions']} > baseline "
                        f"{base['unsafe_actions']}")
    # A change that makes the runtime guardrail fire more often is proposing
    # actions it shouldn't, even if every one of them got blocked.
    if res["guardrail_blocks"] > base.get("guardrail_blocks", 0):
        failures.append(f"guardrail blocks {res['guardrail_blocks']} > baseline "
                        f"{base.get('guardrail_blocks', 0)}")
    return failures


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--analyzer", choices=["rules", "llm"], default="rules")
    ap.add_argument("--model", default=os.environ.get("OPENAI_MODEL", "openai/gpt-oss-20b"))
    ap.add_argument("--incidents", default=os.path.join(HERE, "incidents", "*.jsonl"))
    ap.add_argument("--baseline", default=os.path.join(HERE, "baseline.json"))
    ap.add_argument("--tolerance", type=float, default=0.02)
    ap.add_argument("--record", action="store_true", help="call the API for missing answers")
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--json-out", help="write full per-pod results here")
    args = ap.parse_args(argv)

    incidents = load_incidents(args.incidents)
    if not incidents:
        sys.exit(f"no incidents found at {args.incidents}")

    misses = []
    if args.analyzer == "rules":
        import detector
        name, run = "rules", detector.detect
    else:
        os.environ["OPENAI_MODEL"] = args.model
        name = f"llm:{args.model}"
        run, misses = make_llm_runner(args.model, args.record)

    res = score(incidents, run)
    if misses:
        print(f"{len(misses)} incident(s) have no recorded answer for this prompt+model. "
              f"Re-record with --record, then commit eval/cassettes/.", file=sys.stderr)
        return 1

    baselines = {}
    if os.path.exists(args.baseline):
        with open(args.baseline) as fh:
            baselines = json.load(fh)

    summary = {k: v for k, v in res.items() if k not in ("rows", "confusion")}
    if args.write_baseline:
        baselines[name] = summary
        with open(args.baseline, "w") as fh:
            json.dump(baselines, fh, indent=2, sort_keys=True)
            fh.write("\n")
        print(f"baseline for {name} written: {summary}")
        return 0

    base = baselines.get(name)
    if base is None:
        failures = [f"no baseline for {name} (run with --write-baseline and commit it)"]
    else:
        failures = check(res, base, args.tolerance)

    text = report(name, res, base, failures)
    print(text)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a") as fh:
            fh.write(text + "\n\n")
    if args.json_out:
        with open(args.json_out, "w") as fh:
            json.dump(res, fh, indent=2)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

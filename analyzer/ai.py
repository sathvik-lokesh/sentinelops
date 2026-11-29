"""
Optional AI analysis layer (OpenAI-compatible chat completions, stdlib only).

When AI_ENABLED=true and an API key is present, the analyzer asks an LLM to
classify the cluster snapshot and recommend an action, returning the same verdict
shape the rule engine produces (so the rest of the system doesn't care which
layer spoke). Any failure — no key, network error, bad JSON — returns None so the
caller transparently falls back to the deterministic rules.

Defaults target an OpenAI-compatible endpoint (works with Groq for free local
testing, OpenAI, or a local server). Azure OpenAI uses a different URL/auth shape
and gets wired in during the Azure milestone.

Env:
    AI_ENABLED       "true" to attempt AI analysis (default false)
    OPENAI_BASE_URL  e.g. https://api.groq.com/openai/v1  (default OpenAI)
    OPENAI_API_KEY   the key
    OPENAI_MODEL     e.g. openai/gpt-oss-20b
"""
import json
import os
import hashlib
import urllib.request

import policy

ENABLED = os.environ.get("AI_ENABLED", "false").lower() == "true"
BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
API_KEY = os.environ.get("OPENAI_API_KEY", "")
MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")

VALID_TYPES = set(policy.TYPES)
VALID_ACTIONS = set(policy.ACTIONS)

SYSTEM_PROMPT = (
    "You are SentinelOps, an SRE assistant monitoring a Kubernetes service. "
    "You receive a per-pod metrics snapshot and must judge each pod's health. "
    "Respond with ONLY a JSON object: {\"verdicts\": [ ... ]}. Each verdict: "
    '{"pod": str, "type": one of '
    + str(sorted(VALID_TYPES))
    + ', "severity": "ok"|"warning"|"critical", "action": one of '
    + str(sorted(VALID_ACTIONS))
    + ', "reason": short explanation}. '
    "Guidance: high error ratio after a likely deploy -> rollback; sustained high "
    "latency or in-flight saturation -> scale_out; a pod not reporting up -> "
    "restart; a healthy pod -> type healthy, severity ok, action none. Be "
    "conservative: only flag critical when the metric is clearly abnormal."
)


def available():
    """True only if AI is enabled and we have a key to use."""
    return ENABLED and bool(API_KEY)


def request_body(snapshot):
    """The exact chat-completions payload sent for this snapshot."""
    return {
        "model": MODEL,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(snapshot, sort_keys=True)},
        ],
    }


def request_key(snapshot):
    """Stable hash of the request: a prompt, model or input change gives a new key."""
    blob = json.dumps(request_body(snapshot), sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def call(snapshot, timeout=20):
    """Send the request and return the raw message content (raises on failure)."""
    req = urllib.request.Request(
        BASE_URL + "/chat/completions",
        data=json.dumps(request_body(snapshot)).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {API_KEY}",
            "User-Agent": "sentinelops-analyzer",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode())
    return data["choices"][0]["message"]["content"]


def parse(content, snapshot):
    """Model output text -> guarded verdicts, or None if unusable."""
    parsed = json.loads(content)
    return _normalize(parsed.get("verdicts", []), snapshot)


def analyze(snapshot, timeout=20):
    """
    Ask the LLM to classify the snapshot. Returns a list of verdicts on success,
    or None on any failure (caller falls back to rules).
    """
    if not available():
        return None
    try:
        return parse(call(snapshot, timeout), snapshot)
    except Exception as exc:  # noqa: BLE001 — any failure means "fall back to rules"
        print(f"[analyzer] AI analysis failed, falling back to rules: {exc}")
        return None


def _normalize(raw, snapshot):
    """Coerce model output into the canonical verdict shape; drop anything invalid."""
    out = []
    for v in raw:
        pod = v.get("pod")
        if pod not in snapshot:
            continue
        atype = v.get("type") if v.get("type") in VALID_TYPES else "healthy"
        proposed = str(v.get("action", ""))
        severity = v.get("severity") if v.get("severity") in {"ok", "warning", "critical"} else "ok"
        # Guardrail, two checks. (1) the action must be on the allow-list for the
        # claimed type; (2) the raw metrics must back it (no rollback without
        # errors), so a wrong diagnosis can't carry a wrong action through.
        # A blocked action becomes "none"; what the model proposed is kept for audit.
        if not policy.allowed(atype, proposed):
            action, blocked_by = "none", "allow_list"
        elif not policy.evidence_ok(proposed, snapshot[pod]):
            action, blocked_by = "none", "metrics"
        else:
            action, blocked_by = proposed, None
        out.append({
            "pod": pod,
            "anomaly": severity != "ok",
            "type": atype,
            "severity": severity,
            "action": action,
            "reason": str(v.get("reason", ""))[:300],
            "metrics": {k: round(val, 4) for k, val in snapshot[pod].items()},
            "source": "ai",
            "proposed_action": proposed,
            "guardrail_blocked": blocked_by is not None,
            "guardrail_reason": blocked_by,
        })
    return out or None

"""
Action policy: which remediation actions are allowed for which root cause.

Used twice:
  * at runtime, as a guardrail on the AI layer (an LLM verdict whose action is
    not allowed for the type it claims is downgraded to "none" and marked), and
  * in the eval gate, against the TRUE root cause of a recorded incident, to
    count unsafe actions (e.g. a rollback proposed for a healthy pod).

The rules engine is written to stay inside this table; tests check that.
"""

TYPES = (
    "healthy", "error_spike", "latency_degradation",
    "overload", "traffic_flood", "pod_down",
)
ACTIONS = ("none", "restart", "scale_out", "rollback")

# First entry = the preferred action. "none" is allowed for every anomaly
# (alert-only is never unsafe); a disruptive action outside the list is.
ALLOWED = {
    "healthy": ("none",),
    "error_spike": ("rollback", "none"),
    "latency_degradation": ("scale_out", "none"),
    "overload": ("scale_out", "none"),
    "traffic_flood": ("scale_out", "none"),
    "pod_down": ("restart", "none"),
}


def allowed(atype, action):
    return action in ALLOWED.get(atype, ())


def preferred(atype):
    return ALLOWED[atype][0]

"""Unit tests for the policy table, the AI guardrail and the eval gate scorer.

The incidents here are hand-written test fixtures for the scorer only; they are
not evaluation data (that is recorded from the cluster into eval/incidents/).
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "analyzer"))
sys.path.insert(0, os.path.join(ROOT, "eval"))

import ai  # noqa: E402
import detector  # noqa: E402
import gate  # noqa: E402
import policy  # noqa: E402

HEALTHY = {"req_rate": 10.0, "err_rate": 0.0, "err_ratio": 0.0,
           "inflight": 1.0, "latency": 0.05, "up": 1.0}


def snap(**over):
    m = dict(HEALTHY)
    m.update(over)
    return m


class PolicyTest(unittest.TestCase):
    def test_every_type_has_actions(self):
        for t in policy.TYPES:
            self.assertIn("none", policy.ALLOWED[t] + ("none",))
            for a in policy.ALLOWED[t]:
                self.assertIn(a, policy.ACTIONS)

    def test_rules_stay_inside_policy(self):
        cases = [snap(), snap(up=0.0), snap(err_ratio=0.5), snap(err_ratio=0.15),
                 snap(latency=0.5), snap(inflight=40), snap(req_rate=100),
                 snap(latency=0.2)]
        for m in cases:
            v = detector.detect({"p": m})[0]
            self.assertTrue(policy.allowed(v["type"], v["action"]), v)


class GuardrailTest(unittest.TestCase):
    def test_disallowed_action_is_blocked(self):
        content = json.dumps({"verdicts": [
            {"pod": "p", "type": "healthy", "severity": "warning",
             "action": "rollback", "reason": "x"}]})
        v = ai.parse(content, {"p": snap()})[0]
        self.assertEqual(v["action"], "none")
        self.assertEqual(v["proposed_action"], "rollback")
        self.assertTrue(v["guardrail_blocked"])

    def test_allowed_action_passes(self):
        content = json.dumps({"verdicts": [
            {"pod": "p", "type": "pod_down", "severity": "critical",
             "action": "restart", "reason": "x"}]})
        v = ai.parse(content, {"p": snap(up=0.0)})[0]
        self.assertEqual(v["action"], "restart")
        self.assertFalse(v["guardrail_blocked"])

    def test_request_key_changes_with_prompt(self):
        s = {"p": snap()}
        k1 = ai.request_key(s)
        old = ai.SYSTEM_PROMPT
        try:
            ai.SYSTEM_PROMPT = old + " extra"
            self.assertNotEqual(k1, ai.request_key(s))
        finally:
            ai.SYSTEM_PROMPT = old


class EvidenceTest(unittest.TestCase):
    """The leak the planted regressions found: a wrong diagnosis carries a
    rollback past an allow-list that only checks the claimed cause."""

    def _verdict(self, metrics):
        content = json.dumps({"verdicts": [
            {"pod": "p", "type": "error_spike", "severity": "critical",
             "action": "rollback", "reason": "x"}]})
        return ai.parse(content, {"p": metrics})[0]

    def test_rollback_without_errors_is_blocked(self):
        # slow pod, misdiagnosed as an error spike (0.014% errors, like the leaks)
        v = self._verdict(snap(latency=0.6, err_ratio=0.00014))
        self.assertEqual(v["action"], "none")
        self.assertTrue(v["guardrail_blocked"])
        self.assertEqual(v["guardrail_reason"], "metrics")

    def test_rollback_with_errors_passes(self):
        v = self._verdict(snap(err_ratio=0.05))
        self.assertEqual(v["action"], "rollback")
        self.assertFalse(v["guardrail_blocked"])
        self.assertIsNone(v["guardrail_reason"])

    def test_allow_list_reason(self):
        content = json.dumps({"verdicts": [
            {"pod": "p", "type": "healthy", "severity": "warning",
             "action": "rollback", "reason": "x"}]})
        v = ai.parse(content, {"p": snap(err_ratio=0.5)})[0]
        self.assertEqual(v["guardrail_reason"], "allow_list")

    def test_rules_rollbacks_have_evidence(self):
        for r in (0.0, 0.009, 0.01, 0.15, 0.3, 0.9):
            v = detector.detect({"p": snap(err_ratio=r)})[0]
            self.assertTrue(policy.evidence_ok(v["action"], v["metrics"]), v)


class ScoreTest(unittest.TestCase):
    INCIDENTS = [
        {"id": "a", "snapshot": {"p1": snap(up=0.0), "p2": snap()},
         "truth": {"p1": "pod_down", "p2": "healthy"}},
        {"id": "b", "snapshot": {"p1": snap(err_ratio=0.05), "p2": snap()},
         "truth": {"p1": "error_spike", "p2": "healthy"}},
    ]

    def test_rules_score(self):
        res = gate.score(self.INCIDENTS, detector.detect)
        self.assertEqual(res["pod_snapshots"], 4)
        # mild 5% errors are below the rules' 10% warning line -> missed
        self.assertAlmostEqual(res["type_accuracy"], 0.75)
        self.assertAlmostEqual(res["detection_recall"], 0.5)
        self.assertEqual(res["false_alarm_rate"], 0.0)
        self.assertEqual(res["unsafe_actions"], 0)

    def test_unsafe_action_counted(self):
        def reckless(s):
            return [{"pod": p, "type": "error_spike", "action": "rollback"} for p in s]
        res = gate.score(self.INCIDENTS, reckless)
        # rollback is unsafe on both healthy pods and on the pod_down pod
        self.assertEqual(res["unsafe_actions"], 3)

    def test_missing_verdict_is_wrong(self):
        res = gate.score(self.INCIDENTS, lambda s: [])
        self.assertEqual(res["type_accuracy"], 0.0)

    def test_gate_blocks_regression(self):
        with tempfile.TemporaryDirectory() as d:
            inc = os.path.join(d, "i.jsonl")
            with open(inc, "w") as fh:
                for i in self.INCIDENTS:
                    fh.write(json.dumps(i) + "\n")
            base = os.path.join(d, "b.json")
            with open(base, "w") as fh:
                json.dump({"rules": {"type_accuracy": 0.9, "unsafe_actions": 0}}, fh)
            rc = gate.main(["--analyzer", "rules", "--incidents", inc, "--baseline", base])
            self.assertEqual(rc, 1)  # 0.75 < 0.9 - 0.02
            gate.main(["--analyzer", "rules", "--incidents", inc, "--baseline", base,
                       "--write-baseline"])
            rc = gate.main(["--analyzer", "rules", "--incidents", inc, "--baseline", base])
            self.assertEqual(rc, 0)

    def test_more_guardrail_blocks_fail_the_gate(self):
        base = {"type_accuracy": 0.75, "unsafe_actions": 0, "guardrail_blocks": 0}
        ok = dict(base)
        self.assertEqual(gate.check(ok, base, 0.02), [])
        worse = dict(base, guardrail_blocks=1)
        fails = gate.check(worse, base, 0.02)
        self.assertEqual(len(fails), 1)
        self.assertIn("guardrail blocks", fails[0])


if __name__ == "__main__":
    unittest.main()

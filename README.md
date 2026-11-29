# SentinelOps

An anomaly analyzer for a small Kubernetes service, plus a CI gate that scores it on
recorded incidents before a change can ship. The analyzer reads Prometheus, decides
what's wrong with each pod (error spike, slow responses, overload, pod down, traffic
flood) and recommends a fix (rollback, scale out, restart). It has two engines:
hand-written rules and an LLM, both behind the same action allow-list.

The interesting part is the gate. I injected known faults into a live cluster, recorded
what Prometheus saw, and used the *injected* cause as ground truth. CI replays those
incidents through the analyzer, LLM included (its answers are stored, so CI needs no
API key), and fails the build if root-cause accuracy drops or an unsafe action
appears. To check that the gate actually bites, I planted a bad prompt change and
watched it go red.

Everything runs on a free local k3s cluster. The same manifests were also deployed
once to Azure Kubernetes Service with Terraform, demoed and destroyed in 21 minutes.

## Results

24 recorded scenario runs, 3 snapshots each, 2 pods per snapshot = 144 pod snapshots
(66 sick, 78 healthy). Truth is the injected fault, never an analyzer's opinion.

| engine | root cause | action | detection recall | false alarms | unsafe actions |
|---|---|---|---|---|---|
| rules | **0.875** | **0.833** | **0.909** | 0 | 0 |
| LLM (`openai/gpt-oss-20b` on Groq) | 0.757 | 0.785 | 0.561 | 0 | 0 |

The rules win overall, but not everywhere:

- **The LLM catches every error spike** (18/18), including the mild 5% one the rules
  miss (rules: 12/18, their warning threshold is a 10% error ratio).
- **The LLM is blind to slowness.** It calls 13 of 18 slow-pod snapshots healthy. The
  rules catch all 18.
- **A hung dependency looks like plain latency** to both. Rules label all 12 as
  latency, the LLM gets 2 right. I count that as wrong, though it's a judgement call
  on the label as much as on the analyzer.
- **The LLM misses floods.** At ~130 req/s per pod with 5 ms latency and almost no errors,
  it calls 11 of 12 flood snapshots healthy. The 12th it labels an error spike
  because of a "moderate error rate" that wasn't there (0.014%, about 1 in 7,000). Its
  action was `none`, so nothing unsafe happened. The rules catch all 12.
  Put together with the slowness result, the LLM only really reacts to errors.

### The flood scenario, and why its first version was broken

The first recording never reached flood levels: both engines saw ~19 req/s per pod
against a flood threshold of 80 and called it healthy. Lowering the threshold to fit
would have meant tuning the rules on the data that scores them, so I fixed the test
instead and kept the threshold.

The cause wasn't the load generator. Each target pod is capped at 250m CPU and every
`/work` request burns 50 ms of CPU, so a pod tops out near 18 `/work` req/s however
hard you push. Extra `/work` traffic just turns into latency, which is overload, not
a flood. The flood scenario now adds a separate `floodgen` deployment that sends
cheap requests to `/` (think bots hitting a front page) on top of the normal
traffic. The other 22 runs were left exactly as recorded. Only the 2 flood runs were
re-recorded, and the rules engine didn't change.

Snapshots inside one scenario run are correlated, so treat this as 24 runs with
repeat readings, not 144 independent samples.

## The gate going red

The gate (`eval/gate.py`) fails when root-cause accuracy drops more than 0.02 below
the committed baseline (`eval/baseline.json`), when unsafe actions go up, or when the
runtime guardrail has to block more actions than it does on the baseline. An
unsafe action is one the allow-list (`analyzer/policy.py`) doesn't permit for the
*true* cause, like rolling back a pod that's only slow.

I tried two planted regressions on the LLM prompt (branch `demo/planted-regression`,
one commit each, so CI shows both going red).

On GitHub: [master, green](https://github.com/sathvik-lokesh/sentinelops/actions/runs/46132328153) ·
[planted regression, red at the LLM gate step](https://github.com/sathvik-lokesh/sentinelops/actions/runs/46132327458).

| prompt change | root cause | unsafe actions | guardrail blocks | gate |
|---|---|---|---|---|
| none (baseline) | 0.757 | 0 | 0 | pass |
| 1: "act early, roll back if anything looks elevated" | **0.792** | 1 | 0 | **fail** |
| 2: "slow responses mean a bad release, roll back" | 0.736 | 4 | 3 | **fail** |

**Attempt 1 is the interesting one.** By accuracy it's an improvement: root cause
goes up from 0.757 to 0.792 and detection from 0.561 to 0.652. A gate that only
watched accuracy would wave it through. It fails on a single action. On one flood
snapshot with an error ratio of 0.014%, the model claims an error spike. The baseline prompt
makes the same mistake on that snapshot but stops at `none`. The new prompt turns it
into a rollback of a pod that had nothing wrong with it.

This one only showed up after I fixed the flood scenario (see above). With the
broken flood data attempt 1 passed, and my first draft of this README said so.

**Attempt 2** fails on both counts: root cause drops to 0.736 and 4 rollbacks go out
for pods that were only slow or flooded.

### What the guardrail missed

At runtime the analyzer already has a guardrail: if the LLM proposes an action the
allow-list doesn't permit for the cause it claims, the action is downgraded to
`none`. In attempt 2 it blocked 3 rollbacks, where the model said "latency" and
proposed "rollback".

The other 4 got through, and so did the one in attempt 1. In every one of them the
model also changed its diagnosis to `error_spike`, and rollback is allowed for an
error spike. The guardrail checks the action against what the model *says* is
wrong, so a wrong diagnosis carries a wrong action straight past it. Only the gate,
which knows the injected cause, caught them.

### The fix: check the metrics as well

The guardrail now has a second check that ignores the claimed cause. A rollback
only goes out if the pod's own error ratio is at least 1%
(`ROLLBACK_MIN_ERR_RATIO` in `analyzer/policy.py`). The highest error ratio among
the five leaked rollbacks was 0.014%, and the mildest real error spike in the recorded
set is at 3.7%, so a 1% floor sits between the two.

Replaying the same recorded answers with the new guardrail:

| prompt change | unsafe actions | blocked (allow-list + metrics) | gate |
|---|---|---|---|
| none (baseline) | 0 | 0 | pass |
| 1: "act early, roll back..." | 0 (was 1) | 1 (0 + 1) | fail, 1 block |
| 2: "slow responses mean a bad release..." | 0 (was 4) | 7 (3 + 4) | fail, root cause 0.736 and 7 blocks |

The baseline numbers don't move at all, so the extra check never fires on the
normal prompt. Both regressions stop doing harm at runtime.

That left a problem for the gate. With its one bad rollback blocked, attempt 1 had
no unsafe actions left and better accuracy than the baseline, so it passed. A prompt
that keeps proposing actions the guardrail has to stop is still a worse prompt,
even when nothing gets through. So the gate now also fails when `guardrail_blocks`
goes above the baseline (0 on the normal prompt), and both attempts fail again.

The CI runs linked above are from before this change. The `demo/planted-regression`
branch still has the old guardrail, so its run shows the gate catching the leaks
themselves.

## How the LLM runs in CI without a key

Each LLM answer is stored in `eval/cassettes/<model>.jsonl`, keyed by a hash of the
exact request (system prompt + model + metrics snapshot). CI replays from that file.
If you change the prompt or the model, the keys change, the replay finds nothing and
CI fails until you re-record (`python eval/gate.py --analyzer llm --model ... --record`)
and the new answers are scored. So a prompt change can't sneak through on old answers.

## Architecture

```
  loadgen pods ──► target (2 pods) ──/metrics──► Prometheus ──► Grafana
                     ▲  /chaos                        │
                     │  (fault injection)             ▼
  record_incidents.py ─────────────────────────► analyzer ──► verdicts
        │                                         rules | LLM     (/verdicts, /metrics)
        ▼                                            │
  eval/incidents/*.jsonl ──► eval/gate.py ◄── policy.py allow-list
                              │
                              ▼
                       CI: pass / fail
```

- `app/` is the target service: stdlib Python HTTP, Prometheus metrics, and a
  `/chaos` endpoint (off unless `CHAOS_ENABLED`) that injects errors, latency, hangs,
  or makes the pod's metrics go dark (Prometheus then sees it as down).
- `analyzer/` polls Prometheus every 10 s and writes one verdict per pod:
  type, severity, action, reason, plus the metrics it saw. It exposes them at
  `/verdicts` and as the gauge `sentinel_analyzer_anomaly{pod,type,severity,action}`.
  The LLM layer is optional and any failure falls back to the rules.
- `scripts/record_incidents.py` runs the 12 scenarios (twice each by default) against
  the live cluster and labels every pod with the fault that was injected.

The analyzer **recommends** actions. It doesn't execute them: nothing in this repo
restarts, scales or rolls back on its own yet. The verdict gauge is there so an
operator can act on it later.

## Azure (Terraform)

Two Terraform stacks in `infra/`:

- `infra/budget`: a subscription budget ($10/month) that mails at 50% and 90%
  actual and 100% forecast spend. Applied first and left in place, so a forgotten
  `destroy` still triggers a mail.
- `infra/aks`: resource group, Basic container registry, free-tier AKS with one
  `Standard_DS2_v2` node on an ephemeral OS disk, and an `AcrPull` role so the node
  pulls images with no stored password.

`make aks-deploy` applies the *same* k8s manifests as local k3s. Only the image names
are rewritten to point at the registry. On the demo run (2026-11-28) I injected 40%
errors into one pod under load. The analyzer flagged it `error_spike / critical →
rollback` at 35 to 38% errors and left the other pod healthy. Then everything was
destroyed. Total uptime was 21 minutes.

![Grafana on AKS: one pod's error rate climbs to ~3.5 err/s, the other stays at 0](docs/aks-demo/grafana-aks.png)

![The resource group in Austria East: AKS cluster and container registry](docs/aks-demo/azure-portal.png)

Raw evidence from that run: `docs/aks-demo/kubectl.txt`, `analyzer.log`, `verdicts.json`,
`azure-resources.txt`.

Student subscriptions are fussy: only five regions were allowed, and the B-series VMs
weren't offered at all. That's why the region is `austriaeast` and the node size is
`DS2_v2_Promo`. Check `az vm list-skus` for your own subscription before applying.

## Running it

Needs Docker and k3s (both need sudo to install). The Makefile defaults to
`sudo k3s kubectl`; set `KUBECTL=kubectl` if your kubeconfig works without sudo.

```bash
make up monitor analyzer   # target app, Prometheus + Grafana, analyzer
make analyzer-logs         # live verdicts
make grafana               # dashboard on http://localhost:3000

make test                  # 9 unit tests, no cluster needed
make gate                  # eval gate on the rules engine
python3 eval/gate.py --analyzer llm --model openai/gpt-oss-20b   # LLM, replayed

make loadgen && make record   # re-record incidents (~70 min, resumable)
```

To turn the LLM layer on in the cluster, create a secret with any OpenAI-compatible
endpoint:

```bash
kubectl -n sentinelops create secret generic analyzer-ai \
  --from-literal=AI_ENABLED=true \
  --from-literal=OPENAI_BASE_URL=https://api.groq.com/openai/v1 \
  --from-literal=OPENAI_API_KEY=... \
  --from-literal=OPENAI_MODEL=openai/gpt-oss-20b
make analyzer-redeploy
```

Azure (needs `az login` and Terraform):

```bash
make aks-plan      # review the plan
make aks-apply     # create, then fetch a separate kubeconfig (k3s context untouched)
make aks-push aks-deploy
make aks-destroy   # same day
```

## Limitations

- One model on one provider. `llama-3.3-70b` was no longer on Groq when I recorded,
  so the LLM arm is `gpt-oss-20b` only.
- Small, synthetic incidents: one fault at a time, one small service, no real
  traffic patterns. Good enough to show the gate catching a regression, not to rank
  analyzers in general.
- Floods are cheap requests only. A flood of expensive requests looks like overload
  here, and both engines would call it that.
- No closed loop yet: actions are recommended, not carried out.
- The cassette approach freezes the LLM's answers. If the provider changes the model
  behind the same name, CI won't notice until someone re-records.

## Layout

```
app/        target service + chaos endpoint
analyzer/   Prometheus client, rules, LLM layer, action policy, HTTP server
eval/       gate.py, baseline.json, recorded incidents, LLM cassettes
scripts/    record_incidents.py, attack.sh
k8s/        manifests (app, analyzer, Prometheus + Grafana, loadgen)
infra/      Terraform: budget guard, AKS
tests/      unit tests (policy, cassette keys, gate scoring)
docs/       AKS demo evidence
```

## License

MIT, see [LICENSE](LICENSE).

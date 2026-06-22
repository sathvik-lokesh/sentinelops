# SentinelOps

A self-healing Kubernetes platform: real-time telemetry → AI anomaly detection →
automatic remediation (restart / scale / roll back). Built to run **free** on local
k3s, with real Microsoft Azure services (Monitor, Key Vault, OpenAI) woven in.

> Status: **M3 in progress** — AI anomaly detection (analyzer service).

## Milestones
- **M1** Foundations — Docker multi-stage build + app on local k3s. ✅
- **M2** Real-time telemetry — Prometheus + Grafana (local ✅) + Azure Monitor (M2b, pending).
- **M3** AI anomaly detection — analyzer service: Prometheus → rules + LLM → verdicts. *(current)*
- **M4** Self-healing — KEDA/HPA + a custom operator that auto-mitigates.
- **M5** GitOps + IaC — Argo CD, GitHub Actions, Terraform, Key Vault; optional real-AKS finale.

## Architecture (M1)
```
        curl / attack.sh
              │
              ▼
   ┌─────────────────────┐     k3s (local, free)
   │  Service: target    │
   │  (ClusterIP :80)    │
   └─────────┬───────────┘
             │
     ┌───────┴────────┐
     ▼                ▼
 ┌────────┐      ┌────────┐   Deployment: target (2 replicas)
 │ pod    │      │ pod    │   image: sentinelops/target:dev
 │ :8080  │      │ :8080  │   /  /work  /health  /metrics
 └────────┘      └────────┘
```

## Quick start (after the one-time install — see SETUP below)
```bash
make up        # build image -> import into k3s -> deploy -> wait for ready
make status    # see pods + service
make forward   # expose service at http://localhost:8080  (separate terminal)
curl localhost:8080/        # normal response
curl localhost:8080/metrics # Prometheus metrics
make down      # tear everything down
```

## Monitoring (M2)
```bash
make monitor   # deploy Prometheus + Grafana into the `monitoring` namespace
make prom      # port-forward Prometheus -> http://localhost:9090/targets
make grafana   # port-forward Grafana    -> http://localhost:3000  (admin/admin)
```
Prometheus auto-discovers the target pods via their `prometheus.io/*` annotations
and scrapes `sentinel_*` metrics every 5s. Grafana ships a pre-provisioned
datasource + the **"SentinelOps — Target Service"** dashboard (request rate, error
rate, in-flight, latency, pods-up). Generate live data with `make forward` +
`./scripts/attack.sh flood` in another terminal and watch the graphs move.

Both run with `emptyDir` storage and tiny resource caps to stay light on 8GB RAM.

## AI anomaly analyzer (M3)
A stdlib-only service that polls Prometheus, classifies each target pod, and emits
structured **verdicts** (`type` + `severity` + recommended `action` + `reason`).
Detection is two-layered: deterministic **rules** always run; an optional **LLM**
layer (any OpenAI-compatible endpoint) takes over when enabled, falling back to
rules on any error.

```bash
make analyzer        # build + import + deploy the analyzer (rules-only by default)
make analyzer-logs   # watch live verdicts
make verdicts        # dump current verdicts as JSON (headless)
```
The analyzer exposes `/verdicts` (JSON) and `/metrics` — including
`sentinel_analyzer_anomaly{pod,type,severity,action}`, the signal **M4's
self-healing operator** will act on. Its metrics are auto-scraped by Prometheus.

Enable the AI layer (free with a Groq key; Azure OpenAI wired in at M2b):
```bash
sudo k3s kubectl -n sentinelops create secret generic analyzer-ai \
  --from-literal=AI_ENABLED=true \
  --from-literal=OPENAI_BASE_URL=https://api.groq.com/openai/v1 \
  --from-literal=OPENAI_API_KEY=gsk_... \
  --from-literal=OPENAI_MODEL=llama-3.3-70b-versatile
make analyzer-redeploy    # restart so it picks up the secret
```

Recommended actions by anomaly type: `pod_down → restart`, `error_spike → rollback`,
`latency_degradation`/`overload`/`traffic_flood → scale_out`.

## SETUP (one-time, needs sudo)
See the commands your assistant provided, or:
1. Install Docker Engine (WSL2).
2. Install k3s (`curl -sfL https://get.k3s.io | sh -`).

## Layout
```
app/        target service (stdlib HTTP + Prometheus metrics) + multi-stage Dockerfile
analyzer/   M3 AI anomaly analyzer (prometheus client, rules, AI layer, HTTP server)
k8s/        namespace, deployment, service, monitoring + analyzer manifests
scripts/    attack.sh — traffic / flood generator
Makefile    control panel (make help)
```

## Cost
Local k3s = free. Azure pieces use the Azure for Students $100 credit (no card),
and the optional real-AKS demo runs on spot nodes then `terraform destroy` (cents).

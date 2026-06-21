# SentinelOps control panel
# Usage: make <target>.  Run `make help` to list everything.

IMAGE      := sentinelops/target:dev
NS         := sentinelops
MON_NS     := monitoring
KUBECTL    := sudo k3s kubectl
APP_DIR    := app

.DEFAULT_GOAL := help

.PHONY: help
help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
	  awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

## --- M1 targets ---

.PHONY: build
build: ## Build the target app Docker image
	docker build -t $(IMAGE) $(APP_DIR)

.PHONY: import
import: ## Import the local image into the k3s containerd runtime
	docker save $(IMAGE) -o /tmp/sentinel-target.tar
	sudo k3s ctr images import /tmp/sentinel-target.tar
	rm -f /tmp/sentinel-target.tar

.PHONY: deploy
deploy: ## Apply k8s manifests (namespace, deployment, service)
	$(KUBECTL) apply -f k8s/namespace.yaml
	$(KUBECTL) apply -f k8s/deployment.yaml
	$(KUBECTL) apply -f k8s/service.yaml

.PHONY: up
up: build import deploy ## Build + import + deploy in one shot
	@echo ">> Waiting for pods to become ready..."
	$(KUBECTL) -n $(NS) rollout status deployment/target --timeout=90s
	@$(MAKE) status

.PHONY: status
status: ## Show pods/services in the sentinelops namespace
	@$(KUBECTL) -n $(NS) get pods -o wide
	@echo "---"
	@$(KUBECTL) -n $(NS) get svc

.PHONY: logs
logs: ## Tail logs from all target pods
	$(KUBECTL) -n $(NS) logs -l app=target -f --max-log-requests=10

.PHONY: forward
forward: ## Port-forward the service to localhost:8080
	@echo ">> Open http://localhost:8080  (Ctrl-C to stop)"
	$(KUBECTL) -n $(NS) port-forward svc/target 8080:80

.PHONY: attack
attack: ## Run the load/attack script against the service (needs `make forward` running)
	./scripts/attack.sh

.PHONY: demo
demo: ## (M1) curl the running service a few times
	@for i in 1 2 3; do \
	  $(KUBECTL) -n $(NS) run curl-$$i --rm -i --restart=Never --image=curlimages/curl -- \
	    -s http://target.$(NS).svc.cluster.local/ || true ; \
	done

## --- M2 targets (monitoring) ---

.PHONY: monitor
monitor: ## Deploy Prometheus + Grafana into the monitoring namespace
	$(KUBECTL) apply -f k8s/monitoring.yaml
	@echo ">> Waiting for monitoring stack to become ready..."
	$(KUBECTL) -n $(MON_NS) rollout status deployment/prometheus --timeout=120s
	$(KUBECTL) -n $(MON_NS) rollout status deployment/grafana --timeout=120s
	@$(MAKE) monitor-status

.PHONY: monitor-status
monitor-status: ## Show monitoring pods/services
	@$(KUBECTL) -n $(MON_NS) get pods -o wide
	@echo "---"
	@$(KUBECTL) -n $(MON_NS) get svc

.PHONY: prom
prom: ## Port-forward Prometheus to localhost:9090
	@echo ">> Open http://localhost:9090/targets  (Ctrl-C to stop)"
	$(KUBECTL) -n $(MON_NS) port-forward svc/prometheus 9090:9090

.PHONY: grafana
grafana: ## Port-forward Grafana to localhost:3000 (admin/admin)
	@echo ">> Open http://localhost:3000  -> dashboard 'SentinelOps — Target Service'  (Ctrl-C to stop)"
	$(KUBECTL) -n $(MON_NS) port-forward svc/grafana 3000:3000

.PHONY: monitor-down
monitor-down: ## Delete the monitoring namespace
	-$(KUBECTL) delete namespace $(MON_NS)

.PHONY: down
down: ## Delete all SentinelOps resources from the cluster
	-$(KUBECTL) delete namespace $(NS)

.PHONY: clean
clean: down monitor-down ## Down + remove monitoring + local image
	-docker rmi $(IMAGE)

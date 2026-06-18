# SentinelOps control panel
# Usage: make <target>.  Run `make help` to list everything.

IMAGE      := sentinelops/target:dev
NS         := sentinelops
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

.PHONY: down
down: ## Delete all SentinelOps resources from the cluster
	-$(KUBECTL) delete namespace $(NS)

.PHONY: clean
clean: down ## Down + remove local image
	-docker rmi $(IMAGE)

# SentinelOps control panel
# Usage: make <target>.  Run `make help` to list everything.

IMAGE      := sentinelops/target:dev
ANALYZER_IMAGE := sentinelops/analyzer:dev
NS         := sentinelops
MON_NS     := monitoring
KUBECTL    ?= sudo k3s kubectl
APP_DIR    := app
ANALYZER_DIR := analyzer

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

## --- M3 targets (AI anomaly analyzer) ---

.PHONY: analyzer-build
analyzer-build: ## Build the analyzer Docker image
	docker build -t $(ANALYZER_IMAGE) $(ANALYZER_DIR)

.PHONY: analyzer-import
analyzer-import: ## Import the analyzer image into k3s containerd
	docker save $(ANALYZER_IMAGE) -o /tmp/sentinel-analyzer.tar
	sudo k3s ctr images import /tmp/sentinel-analyzer.tar
	rm -f /tmp/sentinel-analyzer.tar

.PHONY: analyzer
analyzer: analyzer-build analyzer-import ## Build + import + deploy the analyzer
	$(KUBECTL) apply -f k8s/analyzer.yaml
	@echo ">> Waiting for analyzer to become ready..."
	$(KUBECTL) -n $(NS) rollout status deployment/analyzer --timeout=90s
	@$(KUBECTL) -n $(NS) get pods -l app=analyzer -o wide

.PHONY: analyzer-logs
analyzer-logs: ## Tail analyzer verdict logs
	$(KUBECTL) -n $(NS) logs -l app=analyzer -f

.PHONY: verdicts
verdicts: ## Print the analyzer's current verdicts (JSON, headless)
	@$(KUBECTL) -n $(NS) run verdicts-$$$$ --rm -i --restart=Never \
	  --image=curlimages/curl -- \
	  -s http://analyzer.$(NS).svc.cluster.local/verdicts

.PHONY: analyzer-redeploy
analyzer-redeploy: analyzer-build analyzer-import ## Rebuild image + restart analyzer (picks up code/secret changes)
	$(KUBECTL) -n $(NS) rollout restart deployment/analyzer
	$(KUBECTL) -n $(NS) rollout status deployment/analyzer --timeout=90s

## --- P4 targets (incident recording + eval gate) ---

.PHONY: loadgen
loadgen: ## Apply the load generator (starts at 0 replicas)
	$(KUBECTL) apply -f k8s/loadgen.yaml

.PHONY: record
record: loadgen ## Record labelled incidents from the live cluster (~70 min)
	python3 scripts/record_incidents.py --reps 2

.PHONY: test
test: ## Unit tests (no cluster needed)
	python3 -m unittest discover -s tests

.PHONY: gate
gate: ## Run the eval gate on the rules engine
	python3 eval/gate.py --analyzer rules

.PHONY: down
down: ## Delete all SentinelOps resources from the cluster
	-$(KUBECTL) delete namespace $(NS)

.PHONY: clean
clean: down monitor-down ## Down + remove monitoring + local images
	-docker rmi $(IMAGE) $(ANALYZER_IMAGE)

## --- P4 targets (Azure: Terraform + AKS; see infra/) ---
# The AKS kubeconfig lives in its own file so the k3s context is never touched.

AKS_DIR    := infra/aks
AKS_KUBE   := KUBECONFIG=$(CURDIR)/kubeconfig-aks kubectl
ACR         = $(shell terraform -chdir=$(AKS_DIR) output -raw acr_login_server)

.PHONY: aks-plan
aks-plan: ## terraform plan for the AKS stack (needs `az login`)
	terraform -chdir=$(AKS_DIR) init -input=false
	terraform -chdir=$(AKS_DIR) plan -out=tfplan

.PHONY: aks-apply
aks-apply: ## Apply the saved plan, then fetch the AKS kubeconfig
	terraform -chdir=$(AKS_DIR) apply tfplan
	az aks get-credentials -g $$(terraform -chdir=$(AKS_DIR) output -raw resource_group) \
	  -n $$(terraform -chdir=$(AKS_DIR) output -raw cluster_name) -f kubeconfig-aks --overwrite-existing

.PHONY: aks-push
aks-push: build analyzer-build ## Tag + push both images to the registry
	az acr login -n $(ACR)
	docker tag $(IMAGE) $(ACR)/$(IMAGE) && docker push $(ACR)/$(IMAGE)
	docker tag $(ANALYZER_IMAGE) $(ACR)/$(ANALYZER_IMAGE) && docker push $(ACR)/$(ANALYZER_IMAGE)

.PHONY: aks-deploy
aks-deploy: ## Same manifests as k3s, image names pointed at the registry
	$(AKS_KUBE) apply -f k8s/namespace.yaml
	sed 's#image: sentinelops/#image: $(ACR)/sentinelops/#' k8s/deployment.yaml | $(AKS_KUBE) apply -f -
	$(AKS_KUBE) apply -f k8s/service.yaml
	sed 's#image: sentinelops/#image: $(ACR)/sentinelops/#' k8s/analyzer.yaml | $(AKS_KUBE) apply -f -
	$(AKS_KUBE) apply -f k8s/monitoring.yaml
	$(AKS_KUBE) -n $(NS) rollout status deployment/target --timeout=180s
	$(AKS_KUBE) -n $(NS) rollout status deployment/analyzer --timeout=180s
	$(AKS_KUBE) get pods -A -o wide

.PHONY: aks-status
aks-status: ## Pods on AKS
	$(AKS_KUBE) get nodes,pods -A -o wide

.PHONY: aks-destroy
aks-destroy: ## Tear the whole AKS stack down (do this the same day)
	terraform -chdir=$(AKS_DIR) destroy -auto-approve
	rm -f kubeconfig-aks $(AKS_DIR)/tfplan

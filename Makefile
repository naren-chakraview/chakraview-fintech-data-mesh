.PHONY: help install test lint format clean docker-up docker-down policy-test trust-keys trust-test trust-demo trust-smoke opa-containment agent-network agent-test agent-demo agent-up agent-grants agent-run agent-check onboarding-check fabric-sign fabric-publish fabric-test fabric-demo

help:
	@echo "Available commands:"
	@echo "  make install        Install dependencies"
	@echo "  make test           Run all tests"
	@echo "  make test-unit      Run unit tests only"
	@echo "  make test-integration Run integration tests only"
	@echo "  make lint           Run linting checks"
	@echo "  make format         Format code with black"
	@echo "  make docker-up      Start Docker Compose services"
	@echo "  make docker-down    Stop Docker Compose services"
	@echo "  make clean          Remove build artifacts"
	@echo "  make trust-keys     Create dev IdP/CA/signing keys and signed fixture attestations (gitignored)"
	@echo "  make trust-test     Run the trust unit and integration tests (needs the opa binary)"
	@echo "  make trust-demo     Run the before/after trust demos (needs Docker for the side-door demo)"
	@echo "  make trust-smoke    Smoke-test the running stack through the mTLS gateway (run docker compose up first)"
	@echo "  make opa-containment  Check that only each boundary can reach its own OPA, and OPA refuses writes without its token (stack up)"
	@echo "  make agent-network    Check that the agents reach only the boundaries and the IdP, not storage or the audit index (stack up)"
	@echo "  make agent-test     Delegation and governed-write tests (needs the opa binary; run make policy-test too)"
	@echo "  make fabric-demo    The seven fabric demos (run make trust-keys and make fabric-sign first)"
	@echo "  make agent-demo     Before and after demos for agents as governed participants (needs the opa binary)"
	@echo "  make agent-up       Start the compose stack for the agent path (needs make trust-keys and a .env)"
	@echo "  make agent-grants   DEV ONLY: create the agent's read and propose grants (the approval stand-in)"
	@echo "  make agent-run      Run the scripted agent once through the two sidecars, then show its output"
	@echo "  make agent-check    LIVE: a token bound to the agent's certificate is refused for another workload's"
	@echo "  make onboarding-check  LIVE: the deterministic onboarding agent on the customer-intake path (after agent-up)"

install:
	pip install -r requirements.txt

test:
	pytest tests/ -v --cov=domains --cov=platform --cov=shared

test-unit:
	pytest tests/unit -v

test-integration:
	pytest tests/integration -v

test-semantic:
	for t in domains/accounts/src/main/python/semantic domains/risk-compliance/src/main/python/semantic domains/transactions/src/main/python/semantic domains/accounts/tests/integration/test_accounts_rdf_e2e.py domains/risk-compliance/tests/test_integration_e2e.py domains/transactions/tests/test_integration_e2e.py tests/contract; do python3 -m pytest -q $$t || exit 1; done

semantic-drift-demo:
	for d in examples/semantic-drift/demo_*.py; do python3 $$d || exit 1; done

policy-test:
	opa check --strict platform/governance/opa-policies domains/*/policy
	opa test platform/governance/opa-policies domains/*/policy -v

trust-keys:
	python3 tools/dev-idp/make_keys.py
	python3 tools/dev-ca/make_ca.py
	python3 tools/dev-keys/make_signing_key.py
	python3 tools/dev-keys/make_fabric_key.py
	python3 tools/dev-keys/make_opa_auth.py  # each boundary's OPA tokens and authorization policy (G1)
	python3 tools/dev-keys/publish_attestations.py
	python3 tools/dev-gateway/make_config.py
	$(MAKE) fabric-sign  # the policy packages the fabric bundle and its tests read (needs the keys above)
	$(MAKE) fabric-publish  # the bundle the boundaries and the catalog tests read; a stale one fails them

fabric-sign:
	PYTHONPATH=platform python3 -c "from fabric.packages import sign_packages; from pathlib import Path; sign_packages(Path('.'), Path('platform/fabric/keys'), Path('platform/fabric/packages'))"

# Run before `docker compose up`: every boundary admits platform/fabric/out at startup and refuses to start without it.
fabric-publish: fabric-sign
	PYTHONPATH=platform python3 -m fabric.publish --out platform/fabric/out

trust-test:
	python3 -m pytest tests/unit tests/trust -q

trust-demo:
	for d in examples/trust-gaps/demo_*.py; do python3 $$d || exit 1; done

trust-smoke:
	bash tools/smoke/gateway_smoke.sh

agent-network:
	bash tools/smoke/agent_network.sh

opa-containment:
	bash tools/smoke/opa_containment.sh

agent-test:
	python3 -m pytest tests/trust/test_delegation.py tests/trust/test_proposals.py -q

agent-demo:
	for d in examples/agent-gaps/demo_*.py; do python3 $$d || exit 1; done

# Fabric control plane (F1 to F8): the unit tests for the bundle, the gate and its pulls, evidence, the outbox and the catalog.
fabric-test:
	python3 -m pytest tests/unit/test_fabric_bundle.py tests/unit/test_signed_policy.py tests/unit/test_fabric_gate.py tests/unit/test_fabric_runtime.py tests/unit/test_fabric_evidence.py tests/unit/test_fabric_outbox.py tests/unit/test_fabric_catalog.py tests/unit/test_compose_doors.py -q -p no:cacheprovider

# Seven demos, the fabric's before and after (run in CI). Needs make trust-keys and make fabric-sign first.
fabric-demo:
	for d in examples/fabric-gaps/demo_*.py; do python3 $$d || exit 1; done

DOMAINS := accounts counterparties market-data risk-compliance transactions
DOMAIN_SERVICES := $(foreach d,$(DOMAINS),opa-$(d) boundary-$(d) boundary-$(d)-zt)

agent-up:
	docker compose up -d --build postgres dev-idp elasticsearch $(DOMAIN_SERVICES) agent-zt

agent-grants:
	docker compose exec -T boundary-risk-compliance python - < tools/dev-gateway/grant_agent.py

agent-run:
	docker compose up -d --force-recreate --no-deps agent agent-zt
	docker wait chakra-agent
	docker logs chakra-agent

lint:
	flake8 domains platform shared
	mypy domains platform shared

format:
	black domains platform shared tests

docker-up:
	docker-compose up -d

docker-down:
	docker-compose down

clean:
	find . -type d -name __pycache__ -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
	rm -rf .pytest_cache/ build/ dist/ *.egg-info/

agent-check:
	docker compose -f docker-compose.yml -f tools/dev-gateway/check.override.yml up -d --force-recreate --no-deps agent agent-zt
	sleep 5
	docker exec -i chakra-agent python - < tools/dev-gateway/check_binding.py; rc=$$?; \
	docker compose up -d --force-recreate --no-deps agent agent-zt >/dev/null 2>&1; exit $$rc

onboarding-check:
	docker compose up -d --force-recreate --no-deps onboarding-agent onboarding-zt
	docker wait chakra-onboarding-agent
	docker logs chakra-onboarding-agent
	docker inspect -f '{{.State.ExitCode}}' chakra-onboarding-agent | grep -qx 0

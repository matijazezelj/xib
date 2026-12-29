.PHONY: up up-safe down restart logs build clean setup setup-sso smoke update pull-submodules policy backup restore

# --build so a `make update` that moves a submodule actually redeploys its
# code. Without it Compose reuses the existing image and the stack silently
# keeps running the previous commit. Costs ~2s when nothing changed.
up: setup
	docker compose up -d --build

# Recommended: scanners reach Docker through a read-only API proxy instead of mounting
# the Docker socket (which is root on the host). See docker-compose.read-only-proxy.yml.
up-safe: setup
	docker compose -f docker-compose.yml -f docker-compose.read-only-proxy.yml up -d --build

# Fail on mutable image tags, and on Docker socket mounts in the safe (read-only proxy) path. Same checks CI runs.
policy:
	docker compose config --format json > /tmp/xib-compose.json
	python3 scripts/check-image-policy.py --allow-socket /tmp/xib-compose.json
	docker compose -f docker-compose.yml -f docker-compose.read-only-proxy.yml config --format json > /tmp/xib-safe.json
	python3 scripts/check-image-policy.py /tmp/xib-safe.json

down:
	docker compose down

restart:
	docker compose restart

build:
	docker compose build --no-cache

logs:
	docker compose logs -f

setup:
	@bash scripts/init-env.sh
	@if [ -f iib/Makefile ]; then $(MAKE) -C iib generate-secrets; fi
	@if [ -f pib/Makefile ]; then $(MAKE) -C pib ca-password; fi

# Wire up Grafana SSO and PIB OIDC provisioner via Authentik.
# Run this once after 'make up' and Authentik has fully initialised.
setup-sso:
	@bash scripts/setup-sso.sh

smoke: ## Run local runtime smoke checks against the XIB stack
	@bash scripts/smoke-test.sh

# Pull latest commits on all submodules
update:
	git submodule update --remote --merge
	@echo "Submodules updated. Run 'make up' to redeploy."

# Clone submodules if this repo was checked out without --recurse-submodules
pull-submodules:
	git submodule update --init --recursive

# The shared Grafana and Toolbox's own records. Stops Grafana for the copy.
# The products have their own "make backup".
backup:
	@scripts/backup.sh backup

restore:
	@scripts/backup.sh restore "$(BACKUP)"

clean:
	docker compose down -v

# ---------- Integration lab, see tests/integration/README.md ----------
PROFILE ?= smoke
LAB = python3 tests/integration/lab.py
.PHONY: lab-soak lab-doctor lab-up lab-seed lab-test lab-report lab-down lab-clean lab-run lab-self-test

lab-doctor: ## Can this machine run PROFILE?
	@$(LAB) doctor --profile $(PROFILE)
lab-run: ## Start, seed, test, report and remove, in one go. KEEP_LAB=1 keeps it
	@$(LAB) run --profile $(PROFILE)
lab-up:
	@$(LAB) up --profile $(PROFILE)
lab-seed lab-test lab-report lab-down lab-clean:
	@$(LAB) $(@:lab-%=%)
lab-soak: ## Steady traffic for DURATION, 2h by default
	@DURATION=$(or $(DURATION),2h) $(LAB) run --profile soak
lab-self-test: ## The lab's own tests, without Docker
	@python3 -m unittest discover -s tests/integration -p 'test_*.py'

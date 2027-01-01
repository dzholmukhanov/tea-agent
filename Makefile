.PHONY: init oauth check up up-assistant up-assistant-only up-media up-media-quicksync up-all down vpn-check vpn-update-servers recyclarr-sync test test-invariants lint security-check

PYTHON ?= python3
COMPOSE ?= docker compose

init:
	$(PYTHON) scripts/setup.py $(INIT_ARGS)

oauth:
	$(PYTHON) scripts/setup.py --oauth-helper $(OAUTH_ARGS)

check:
	$(PYTHON) scripts/setup.py --check

up-assistant:
	$(COMPOSE) --profile assistant up -d

# Start only assistant + selected MCP service(s), e.g.:
#   make up-assistant-only SERVICES="mcp-media"
up-assistant-only:
	$(COMPOSE) --profile assistant up -d --build --no-deps $(SERVICES) assistant

up-media:
	$(COMPOSE) --profile media up -d

up-media-quicksync:
	$(COMPOSE) -f docker-compose.yml -f compose.intel-quicksync.yml --profile media up -d

up: up-assistant

up-all:
	$(COMPOSE) --profile assistant --profile media --profile cart-worker up -d

down:
	$(COMPOSE) --profile assistant --profile media --profile cart-worker down

vpn-check:
	docker ps --filter name=tea-gluetun --filter name=tea-qbittorrent --format "table {{.Names}}\t{{.Status}}"
	docker exec tea-gluetun wget -O- --timeout=5 https://ipinfo.io

vpn-update-servers:
	@set -a && [ -f .env ] && . ./.env && set +a; \
	if [ -z "$$VPN_SERVICE_PROVIDER" ]; then \
		echo "VPN_SERVICE_PROVIDER is not set in .env"; \
		exit 1; \
	fi; \
	DATA_DIR="$${DATA_DIR:-/data}"; \
	MEDIA_UID="$${MEDIA_UID:-10002}"; \
	MEDIA_GID="$${MEDIA_GID:-10002}"; \
	docker run --rm -v "$$DATA_DIR/config/gluetun:/gluetun" qmcgaw/gluetun:v3 update -enduser -providers "$$VPN_SERVICE_PROVIDER" -minratio 0.5 && \
	sudo chown -R "$$MEDIA_UID:$$MEDIA_GID" "$$DATA_DIR/config/gluetun" && \
	sudo chmod 755 "$$DATA_DIR/config/gluetun" && \
	sudo chmod 644 "$$DATA_DIR/config/gluetun/servers.json" && \
	$(COMPOSE) --profile media up -d --force-recreate gluetun qbittorrent

recyclarr-sync:
	$(COMPOSE) --profile media up -d --force-recreate recyclarr
	docker exec tea-recyclarr recyclarr sync

test-invariants:
	@if $(PYTHON) -c "import yaml" >/dev/null 2>&1; then \
		$(PYTHON) -m unittest discover -s tests -p "test_invariants.py" -v; \
	elif command -v uv >/dev/null 2>&1; then \
		uv run --no-project --with pyyaml --with pytest pytest tests/test_invariants.py -v; \
	else \
		echo "PyYAML is required to run invariant tests (install via uv sync --extra dev)"; \
		exit 1; \
	fi

test: test-invariants
	@if command -v pytest >/dev/null 2>&1; then \
		pytest -v; \
	elif command -v uv >/dev/null 2>&1 && [ -d .venv ]; then \
		uv run pytest -v; \
	else \
		$(PYTHON) -m unittest discover -s tests -v; \
	fi

lint:
	@if command -v ruff >/dev/null 2>&1; then \
		ruff check . && ruff format --check .; \
	elif command -v uv >/dev/null 2>&1 && [ -d .venv ]; then \
		uv run ruff check . && uv run ruff format --check .; \
	else \
		echo "ruff not installed. Install dev deps with: uv sync --extra dev"; \
		exit 1; \
	fi

security-check:
	@if command -v gitleaks >/dev/null 2>&1; then \
		gitleaks detect --config .gitleaks.toml --no-git --verbose; \
	else \
		echo "gitleaks not installed. Install via brew install gitleaks"; \
		exit 1; \
	fi

.PHONY: init oauth check up up-assistant up-media up-media-quicksync up-all down test test-invariants lint security-check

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

up-media:
	$(COMPOSE) --profile media up -d

up-media-quicksync:
	$(COMPOSE) -f docker-compose.yml -f compose.intel-quicksync.yml --profile media up -d

up: up-assistant

up-all:
	$(COMPOSE) --profile assistant --profile media --profile cart-worker up -d

down:
	$(COMPOSE) --profile assistant --profile media --profile cart-worker down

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

.PHONY: check lint format format-check typecheck test install

UV ?= uv

# The same fast, read-only checks run in CI.
check: lint format-check typecheck

lint:
	$(UV) run --locked ruff check .

format-check:
	$(UV) run --locked ruff format --check --diff .

typecheck:
	$(UV) run --locked ty check

install:
	$(UV) tool install --reinstall --python '>=3.12' .
	@echo 'For a new workspace, run baton init. See baton init --help for optional MCP credentials.'

format:
	$(UV) run --locked ruff check --select I --fix .
	$(UV) run --locked ruff format .

test:
	$(UV) run --locked pytest -q -n auto

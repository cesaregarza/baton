.PHONY: install check lint format format-check typecheck test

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
	$(UV) tool install --python '>=3.12' .
	@echo 'For a new local workspace, run baton init. See baton init --help for MCP setup.'

format:
	$(UV) run --locked ruff check --select I --fix .
	$(UV) run --locked ruff format .

test:
	$(UV) run --locked pytest -q -n auto

.PHONY: check lint test

check: lint test

lint:
	uvx ruff check --config pyproject.toml src tests

test:
	uv run --with pytest pytest -q

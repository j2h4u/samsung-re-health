set positional-arguments

dev := "uv run --locked --extra dev"

test *args: check
    {{ dev }} pytest -p no:tach "$@"

test-optimized *args: check
    {{ dev }} python -O -m pytest -p no:tach "$@"

check: format
    {{ dev }} ruff check .
    {{ dev }} tach check --exact

[private]
format:
    {{ dev }} ruff check --fix-only .
    {{ dev }} ruff format .

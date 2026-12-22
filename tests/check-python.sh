set -eu

uv lock --check
uv run --locked ruff check --no-fix services infra tests
uv run --locked ruff format --check services infra tests
uv run --locked bandit -q -r services infra -x services/auth-gw/tests,services/rental/tests
uv run --locked mypy
export PYTHONPATH=.:services/auth-gw:services/fleet:services/rental:services/iot:services/analytics
uv run --locked slotscheck --pythonpath . -m services -m auth_gw -m fleet -m rental -m iot -m analytics
uv run --locked lint-imports --config pyproject.toml
uv run --locked --env-file .env.example python infra/openapi/public.py >/dev/null

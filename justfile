default:
    just --list

sync:
    uv sync --locked --all-groups
    npm --prefix client ci --ignore-scripts --no-audit --no-fund

check:
    bash tests/check.sh

lint: check

format:
    uv run --locked ruff check --fix services infra tests
    uv run --locked ruff format services infra tests
    npm --prefix client run format

test-local:
    uv run --locked pytest -q services tests/unit
    npm --prefix client test
    npm --prefix client run build

test: test-local
    sh tests/coverage/local.sh

all: check test

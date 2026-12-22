FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv UV_LINK_MODE=copy UV_HTTP_TIMEOUT=180 uv sync --locked --no-dev --group tests
COPY alembic.ini ./
COPY infra/alembic/ infra/alembic/
COPY infra/openapi/ infra/openapi/
COPY docs/contracts/rest-examples.json docs/contracts/
COPY services/ services/
COPY tests/ tests/
CMD ["uv", "run", "--no-sync", "pytest", "-q"]

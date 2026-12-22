FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv UV_LINK_MODE=copy UV_HTTP_TIMEOUT=180 uv sync --locked --no-dev
COPY alembic.ini ./
COPY infra/alembic/ infra/alembic/
COPY services/analytics/ services/analytics/
COPY services/nats_connection.py services/
ENV PYTHONPATH=/app
USER 10001
CMD [".venv/bin/uvicorn", "analytics.main:create_app", "--app-dir", "services/analytics", "--factory", "--host", "0.0.0.0", "--no-access-log"]

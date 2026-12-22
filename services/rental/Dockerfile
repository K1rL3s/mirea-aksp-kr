FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv UV_LINK_MODE=copy UV_HTTP_TIMEOUT=180 uv sync --locked --no-dev
COPY alembic.ini ./
COPY infra/alembic/ infra/alembic/
COPY services/rental/ services/rental/
COPY services/api_docs.py services/nats_connection.py services/telematics.py services/
ENV PYTHONPATH=/app
USER 10001
CMD [".venv/bin/uvicorn", "rental.main:create_app", "--app-dir", "services/rental", "--factory", "--host", "0.0.0.0", "--no-access-log"]

FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv UV_LINK_MODE=copy UV_HTTP_TIMEOUT=180 uv sync --locked --no-dev
COPY services/api_docs.py services/nats_connection.py services/telematics.py services/
COPY services/iot/ services/iot/
ENV PYTHONPATH=/app:/app/services/iot
USER 10001
CMD [".venv/bin/uvicorn", "iot.main:create_app", "--factory", "--host", "0.0.0.0", "--no-access-log"]

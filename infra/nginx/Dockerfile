FROM node:24-bookworm-slim AS web
WORKDIR /client
COPY client/package.json client/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --ignore-scripts --no-audit --no-fund
COPY client/ ./
RUN npm run build && cp node_modules/swagger-ui-dist/swagger-ui.css \
    node_modules/swagger-ui-dist/swagger-ui-bundle.js \
    node_modules/swagger-ui-dist/swagger-ui-bundle.js.LICENSE.txt dist/api-docs/

FROM python:3.12-slim-bookworm AS contract
COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv UV_LINK_MODE=copy UV_HTTP_TIMEOUT=180 uv sync --locked --no-dev
COPY .env.example ./
COPY services/ services/
COPY infra/openapi/public.py ./
COPY docs/contracts/rest-examples.json docs/contracts/
ENV PYTHONPATH=/app:/app/services/auth-gw:/app/services/fleet:/app/services/rental:/app/services/iot
RUN set -a && . ./.env.example && .venv/bin/python public.py > /openapi.json

FROM nginx:1.28-alpine
COPY infra/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY --from=web /client/dist/ /var/www/carsharing/
COPY --from=contract /openapi.json /var/www/carsharing/api-docs/openapi.json

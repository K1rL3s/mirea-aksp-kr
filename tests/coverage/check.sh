set -eu
: "${COMPOSE_PROJECT_NAME:?Use a disposable Compose project}"
export NGINX_PORT="${NGINX_PORT:-0}"

compose() {
    docker compose --env-file .env.example -f docker-compose.yml \
        -f tests/integration/compose.checks.yml -f tests/coverage/compose.yml "$@"
}

compose -f tests/integration/compose.rental.yml config --quiet
compose config --quiet
compose build checks
compose run --rm checks sh -ec '
    rm -f /coverage/.coverage*
    chmod 1777 /coverage
    cp -r .venv/lib/python3.12/site-packages/coverage tests/coverage/sitecustomize.py tests/coverage/.coveragerc /coverage/
'
compose -f tests/integration/compose.rental.yml up -d --build --wait postgres redis nats auth-gw fleet rental nginx
compose -f tests/integration/compose.rental.yml run --rm --use-aliases checks sh -ec '
    uv run --no-sync coverage run -m pytest -q --allow-hosts=postgres,redis,nats,nginx,auth-gw,fleet,rental --ignore=tests/integration/test_iot.py --ignore=tests/integration/test_analytics.py
'
compose up -d --build --wait rental iot simulator analytics prometheus loki alloy grafana
compose run --rm checks uv run --no-sync coverage run -m pytest -q tests/integration/test_analytics.py tests/integration/test_iot.py
compose stop auth-gw fleet rental iot simulator analytics
compose run --rm checks sh -ec '
    uv run --no-sync coverage combine
    uv run --no-sync coverage report --fail-under=80
'

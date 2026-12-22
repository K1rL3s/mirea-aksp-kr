set -eu
export COMPOSE_PROJECT_NAME="aksp-checks-$(date +%s)-$$"
export NGINX_PORT=0
export COMPOSE_FILE=docker-compose.yml:tests/integration/compose.checks.yml:tests/coverage/compose.yml
trap 'docker compose --env-file .env.example --profile test down --volumes --rmi local' EXIT
sh tests/coverage/check.sh

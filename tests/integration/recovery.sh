set -eu
: "${COMPOSE_PROJECT_NAME:?Use a disposable Compose project}"

compose() {
    docker compose --env-file .env.example -f docker-compose.yml \
        -f tests/integration/compose.checks.yml "$@"
}

probe() {
    compose run -T --rm -e PYTHONPATH=/app:/app/services/iot checks \
        uv run --no-sync python tests/integration/measure_recovery.py "$@"
}

rental=$(compose ps -q rental)
analytics=$(compose ps -q analytics)
before=$(docker inspect -f '{{.RestartCount}}' "$rental")
test "$(docker inspect -f '{{.State.Health.Status}}' "$rental")" = healthy

started=$(date +%s)
compose exec -T rental python -c 'import os, signal; os.kill(1, signal.SIGTERM)'
deadline=$((started + 30))
until [ "$(docker inspect -f '{{.RestartCount}} {{.State.Health.Status}}' "$rental")" = "$((before + 1)) healthy" ]; do
    test "$(date +%s)" -lt "$deadline"
    sleep 1
done
printf 'rental_restart before=%s after=%s ready_seconds=%s\n' \
    "$before" "$((before + 1))" "$(($(date +%s) - started))"

compose stop analytics
stopped=$(date +%s)
trap 'compose start analytics' EXIT
evidence=$(probe outage)
test "$(docker inspect -f '{{.State.Running}}' "$analytics")" = false
printf 'analytics_stopped_seconds=%s evidence=%s\n' "$(($(date +%s) - stopped))" "$evidence"
started=$(date +%s)
compose start analytics
trap - EXIT
probe replay "$evidence"
printf 'analytics_restart_to_replay_observed_seconds=%s\n' "$(($(date +%s) - started))"

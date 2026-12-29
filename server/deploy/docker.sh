#!/usr/bin/env bash
# One local owner of the installed Compose deployment. Never source env files.
set -Eeuo pipefail
APP=/opt/watchsync
CONFIG=/etc/watchsync
CONTAINER=mda-watchsync

compose() {
    docker compose --project-name mda-watchsync --env-file "$CONFIG/compose.env" \
        --file "$APP/deploy/compose.yaml" "$@"
}

owned_container() {
    [[ "$(docker inspect --format '{{index .Config.Labels "xyz.mda.service"}}' "$CONTAINER" 2>/dev/null)" == watchsync ]]
}

stop_writer() {
    local label running
    if label="$(docker inspect --format '{{index .Config.Labels "xyz.mda.service"}}' "$CONTAINER" 2>/dev/null)"; then
        [[ "$label" == watchsync ]] || { echo 'Контейнер принадлежит другой службе.' >&2; return 1; }
        compose down --timeout 600 || return 1
    else
        # inspect failure alone can mean a dead daemon, not a missing writer.
        docker info >/dev/null 2>&1 || return 1
    fi
    running="$(docker ps --quiet --filter "name=^/$CONTAINER$" --filter status=running)" || return 1
    [[ -z "$running" ]] || { echo 'Завершение контейнера не подтверждено.' >&2; return 1; }
}

case "${1:-}" in
    supervise)
        python3 "$APP/deploy/runtime.py" recover --supervisor
        # A recovered legacy unit is reloaded for systemd's next start; do not
        # execute a Docker image against a restored venv-only installation.
        [[ -f "$APP/deploy/compose.yaml" && -f "$CONFIG/compose.env" ]] || exit 1
        compose up --detach --wait --wait-timeout 120 --remove-orphans
        owned_container || { echo 'Не подтверждён владелец контейнера MDA.' >&2; exit 1; }
        code="$(docker wait "$CONTAINER")"
        [[ "$code" =~ ^[0-9]+$ ]] || exit 1
        exit "$code"
        ;;
    stop)
        stop_writer
        ;;
    health)
        owned_container
        docker exec "$CONTAINER" python deploy/runtime.py health
        ;;
    logs)
        owned_container
        docker logs --timestamps --tail 2000 "$CONTAINER" 2>&1
        ;;
    analytics)
        shift
        owned_container
        docker exec "$CONTAINER" python -m app.analytics "$@"
        ;;
    backup)
        shift
        exec python3 "$APP/deploy/runtime.py" backup "$@"
        ;;
    restore)
        shift
        exec python3 "$APP/deploy/runtime.py" restore "$@"
        ;;
    tariff)
        shift
        exec python3 "$APP/deploy/runtime.py" tariff "$@"
        ;;
    *)
        echo 'Использование: docker.sh supervise|stop|health|logs|analytics|backup FILE|restore FILE|tariff FILE' >&2
        exit 2
        ;;
esac

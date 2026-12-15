#!/usr/bin/env bash
# Project Athena — day-to-day commands for the production server.
#
#   ./scripts/prod/athena.sh up          build images and start everything
#   ./scripts/prod/athena.sh update      pull the latest main and redeploy
#   ./scripts/prod/athena.sh status      containers + health check
#   ./scripts/prod/athena.sh logs [svc]  follow logs (all, or one service)
#   ./scripts/prod/athena.sh restart [svc]
#   ./scripts/prod/athena.sh down        stop everything (data is kept)
#   ./scripts/prod/athena.sh backup      database backup now
#   ./scripts/prod/athena.sh restore F   restore the database from dump F
#
# Every command uses infra/docker-compose.yml + infra/docker-compose.prod.yml
# with infra/.env.prod. See docs/deployment/oracle-free-tier.md.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$ROOT/infra/.env.prod"

if [ ! -f "$ENV_FILE" ]; then
    echo "athena: $ENV_FILE is missing. Run scripts/prod/setup-server.sh first." >&2
    exit 1
fi

dc() {
    docker compose \
        --project-name athena \
        --env-file "$ENV_FILE" \
        -f "$ROOT/infra/docker-compose.yml" \
        -f "$ROOT/infra/docker-compose.prod.yml" \
        "$@"
}

domain() { grep -E '^ATHENA_DOMAIN=' "$ENV_FILE" | tail -1 | cut -d= -f2-; }

health() {
    local d; d="$(domain)"
    echo "-- local (nginx on 127.0.0.1:8080)"
    curl -fsS --max-time 10 http://127.0.0.1:8080/health && echo || echo "local health check FAILED"
    if [ -n "$d" ]; then
        echo "-- public (https://$d)"
        curl -fsS --max-time 15 "https://$d/health" && echo || echo "public health check FAILED (DNS or certificate not ready yet?)"
    fi
}

cmd="${1:-}"; shift || true
case "$cmd" in
    up)
        dc up -d --build --remove-orphans
        echo "Started. The first start also downloads the chat model; follow it with:"
        echo "  $0 logs ollama-pull"
        ;;
    update)
        git -C "$ROOT" pull --ff-only
        dc up -d --build --remove-orphans
        docker image prune -f >/dev/null
        health
        ;;
    status)
        dc ps
        health
        ;;
    logs)
        dc logs -f --tail=200 "$@"
        ;;
    restart)
        dc restart "$@"
        ;;
    down)
        dc down
        ;;
    backup)
        exec "$ROOT/scripts/prod/backup.sh"
        ;;
    restore)
        file="${1:-}"
        if [ -z "$file" ] || [ ! -f "$file" ]; then
            echo "usage: $0 restore /path/to/athena-db-YYYYmmdd-HHMMSS.dump" >&2
            exit 1
        fi
        # shellcheck disable=SC1090
        set -a; . "$ENV_FILE"; set +a
        read -r -p "This REPLACES the live database with $file. Type 'restore' to go on: " ok
        [ "$ok" = "restore" ] || { echo "Cancelled."; exit 1; }
        dc stop api
        dc exec -T postgres pg_restore --clean --if-exists --no-owner \
            -U "${ATHENA_POSTGRES_USER:-athena}" -d "${ATHENA_POSTGRES_DB:-athena}" < "$file"
        dc start api
        echo "Restored. Clearing the cache so old search results aren't served."
        dc exec -T redis redis-cli FLUSHALL >/dev/null
        ;;
    *)
        sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
        exit 1
        ;;
esac

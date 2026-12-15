#!/usr/bin/env bash
# Project Athena — database backup (production).
#
# Writes a compressed pg_dump to $BACKUP_DIR, keeps the newest $BACKUP_KEEP,
# and, when BACKUP_PAR_URL is set, also uploads the dump to Oracle Object
# Storage through that pre-authenticated request URL. setup-server.sh runs
# this every night from cron; run it by hand with `athena.sh backup`.
#
# Uploaded files themselves (the api_storage volume) are not backed up:
# Athena only reads them again to retry a document whose ingestion failed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$ROOT/infra/.env.prod"
# shellcheck disable=SC1090
set -a; . "$ENV_FILE"; set +a

BACKUP_DIR="${BACKUP_DIR:-/opt/athena-backups}"
BACKUP_KEEP="${BACKUP_KEEP:-7}"
mkdir -p "$BACKUP_DIR"

stamp="$(date -u +%Y%m%d-%H%M%S)"
name="athena-db-$stamp.dump"
tmp="$BACKUP_DIR/.$name.partial"

docker compose --project-name athena --env-file "$ENV_FILE" \
    -f "$ROOT/infra/docker-compose.yml" -f "$ROOT/infra/docker-compose.prod.yml" \
    exec -T postgres pg_dump -Fc -Z 6 \
    -U "${ATHENA_POSTGRES_USER:-athena}" -d "${ATHENA_POSTGRES_DB:-athena}" > "$tmp"

# An empty or tiny file means pg_dump failed part-way; keep the old backups.
if [ ! -s "$tmp" ] || [ "$(stat -c %s "$tmp")" -lt 1024 ]; then
    rm -f "$tmp"
    echo "backup: dump looks empty, not keeping it" >&2
    exit 1
fi
mv "$tmp" "$BACKUP_DIR/$name"
chmod 600 "$BACKUP_DIR/$name"
echo "backup: wrote $BACKUP_DIR/$name ($(du -h "$BACKUP_DIR/$name" | cut -f1))"

# Keep only the newest $BACKUP_KEEP local dumps.
ls -1t "$BACKUP_DIR"/athena-db-*.dump 2>/dev/null | tail -n +"$((BACKUP_KEEP + 1))" | xargs -r rm -f

if [ -n "${BACKUP_PAR_URL:-}" ]; then
    case "$BACKUP_PAR_URL" in
        https://*/o/) ;;
        *) echo "backup: BACKUP_PAR_URL must start with https:// and end in /o/" >&2; exit 1 ;;
    esac
    curl -fsS --retry 3 -X PUT --data-binary @"$BACKUP_DIR/$name" "${BACKUP_PAR_URL}${name}" >/dev/null
    echo "backup: uploaded $name to object storage"
fi

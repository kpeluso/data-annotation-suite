#!/usr/bin/env bash
# Backup = (1) logical dump of the PostgreSQL system of record, (2) mirror of the object-storage bucket.
#   scripts/backup.sh /path/to/backup-dir            (run from the repo root on the Docker host; reads .env)
# Restore drill: scripts/restore.sh. Keep backups OFF this host for real protection (that costs storage: your call).
set -euo pipefail
DEST="${1:?usage: backup.sh <backup-dir>}"; TS="$(date -u +%Y%m%dT%H%M%SZ)"
set -a; . ./.env; set +a
mkdir -p "$DEST/db" "$DEST/objects"
PGURL="${DATABASE_URL/postgresql+psycopg:/postgresql:}"
docker run --rm --network host -e PGURL="$PGURL" postgres:16-alpine sh -c 'pg_dump --format=custom --no-owner --no-privileges "$PGURL"' > "$DEST/db/das-$TS.dump"
docker run --rm --network "$(basename "$PWD")_internal" -v "$DEST/objects:/backup" --entrypoint sh minio/mc -c \
  "mc alias set local http://minio:9000 '$S3_ACCESS_KEY' '$S3_SECRET_KEY' >/dev/null && mc mirror --overwrite --preserve local/${S3_BUCKET:-das-media} /backup/${S3_BUCKET:-das-media}"
ls -1t "$DEST/db"/das-*.dump | tail -n +15 | xargs -r rm --      # keep the 14 newest database dumps
echo "backup complete: $DEST/db/das-$TS.dump ($(du -h "$DEST/db/das-$TS.dump" | cut -f1)), objects mirrored to $DEST/objects"

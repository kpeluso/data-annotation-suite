#!/usr/bin/env bash
# Restore into the database named by RESTORE_DATABASE_URL (deliberately NOT read from .env, so a restore can never
# overwrite the live database by accident) and mirror objects back into the bucket.
#   RESTORE_DATABASE_URL=postgresql://... scripts/restore.sh /path/to/backup-dir das-YYYYMMDDTHHMMSSZ.dump
set -euo pipefail
DEST="${1:?usage: restore.sh <backup-dir> <dump-file>}"; DUMP="${2:?dump file name}"
: "${RESTORE_DATABASE_URL:?set RESTORE_DATABASE_URL to an EMPTY target database}"
set -a; . ./.env; set +a
docker run --rm -i --network host -e PGURL="$RESTORE_DATABASE_URL" postgres:16-alpine sh -c 'pg_restore --no-owner --no-privileges --exit-on-error -d "$PGURL"' < "$DEST/db/$DUMP"
docker run --rm --network "$(basename "$PWD")_internal" -v "$DEST/objects:/backup:ro" --entrypoint sh minio/mc -c \
  "mc alias set local http://minio:9000 '$S3_ACCESS_KEY' '$S3_SECRET_KEY' >/dev/null && mc mb -p local/${S3_BUCKET:-das-media} && mc mirror --preserve /backup/${S3_BUCKET:-das-media} local/${S3_BUCKET:-das-media}"
echo "restore complete. Point DATABASE_URL at the restored database and run: docker compose up -d"

#!/usr/bin/env sh
# Back up the Postgres database and the media volume of the Docker stack.
#   deploy/backup.sh [backup-dir]        (default ./backups; keeps the last 14 of each)
# Schedule it daily, e.g. cron: 30 2 * * * cd /srv/gunina && deploy/backup.sh /srv/backups
# Copy the backup dir off this server (object storage, another host): a backup on the same
# disk doesn't survive losing the disk.
set -eu

DEST="${1:-./backups}"
KEEP="${KEEP:-14}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$DEST"

echo "Dumping database..."
docker compose exec -T db pg_dump -U gunina -d gunina_wa --format=custom --no-owner \
  > "$DEST/db-$STAMP.dump"

echo "Archiving media..."
docker compose run --rm --no-deps -T -v "$(cd "$DEST" && pwd)":/backup --entrypoint sh api \
  -c "tar -czf /backup/media-$STAMP.tar.gz -C /app/storage media"

# Keep only the newest $KEEP of each kind.
for kind in db media; do
  ls -1t "$DEST"/"$kind"-* 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f
done

echo "Done: $DEST/db-$STAMP.dump, $DEST/media-$STAMP.tar.gz"
echo "Restore DB:    docker compose exec -T db pg_restore -U gunina -d gunina_wa --clean --if-exists < $DEST/db-$STAMP.dump"
echo "Restore media: docker compose run --rm --no-deps -T -v \"\$PWD/$DEST\":/backup --entrypoint sh api -c 'tar -xzf /backup/media-$STAMP.tar.gz -C /app/storage'"

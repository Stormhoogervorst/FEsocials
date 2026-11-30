#!/usr/bin/env bash
# Dagelijkse kopie van de database; de laatste 30 blijven staan.
set -euo pipefail
APP_DIR=$(cd "$(dirname "$0")/.." && pwd)
DB="$APP_DIR/data/signals.db"
[ -f "$DB" ] || exit 0
sqlite3 "$DB" ".backup '$APP_DIR/data/backups/signals-$(date +%F).db'"
ls -1t "$APP_DIR"/data/backups/signals-*.db | tail -n +31 | xargs -r rm -f

#!/usr/bin/env bash

set -euo pipefail

readonly OFFLINEIMAP_BIN="/usr/bin/offlineimap"
readonly OFFLINEIMAP_CONFIG="/home/jagane/.offlineimaprc"
readonly MBOX_EXPORTER="/home/jagane/bin/archive_to_mbox.py"
# readonly EXPORTER_PYTHON="/home/jagane/venv-yoja/bin/python3"
readonly EXPORTER_PYTHON="/home/jagane/working/gmail_to_db/.venv/bin/python3"
readonly MAIL_ARCHIVE_BIN="/home/jagane/working/gmail_to_db/.venv/bin/mail-archive"
readonly MAIL_ARCHIVE_DSN="postgresql:///mail_archive"
readonly MBOX_DIR="/home/jagane/takeout-jul16-2026/split"

log() {
    printf '%s %s\n' "$(date --iso-8601=seconds)" "$*"
}

log "Mail archive sync started"

"$OFFLINEIMAP_BIN" -u basic -c "$OFFLINEIMAP_CONFIG"
"$EXPORTER_PYTHON" "$MBOX_EXPORTER"

shopt -s nullglob
mbox_files=("$MBOX_DIR"/*.mbox)
if ((${#mbox_files[@]} == 0)); then
    log "No mbox files found in $MBOX_DIR"
    exit 1
fi

"$MAIL_ARCHIVE_BIN" --dsn "$MAIL_ARCHIVE_DSN" ingest "${mbox_files[@]}"

log "Mail archive sync completed successfully"

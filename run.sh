#!/usr/bin/env bash
set -e
log() { echo "[$(date +%H:%M:%S)] $*"; }

OPTIONS=/data/options.json
UPDATE=true
if [ -f "$OPTIONS" ]; then
    UPDATE=$(jq -r 'if .update_ytdlp_on_start == false then "false" else "true" end' "$OPTIONS")
fi

if [ "$UPDATE" = "true" ]; then
    log "Updating yt-dlp to the latest nightly..."
    pip install -q --no-cache-dir -U --pre "yt-dlp[default]" \
        || log "WARNING: yt-dlp update failed, using the bundled version"
fi

log "Starting PO token provider..."
(cd /app && node build/main.js) &

export DATA_DIR=/data
export PORT=8765  # must match ingress_port in config.yaml
log "Starting YouTube Cast..."
exec python3 -m app.main

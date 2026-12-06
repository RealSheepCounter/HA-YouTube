#!/usr/bin/with-contenv bashio
set -e

if bashio::config.true 'update_ytdlp_on_start'; then
    bashio::log.info "Updating yt-dlp to the latest nightly..."
    pip install -q --no-cache-dir -U --pre "yt-dlp[default]" \
        || bashio::log.warning "yt-dlp update failed, using the bundled version"
fi

bashio::log.info "Starting PO token provider..."
node /opt/bgutil/server/build/main.js &

export DATA_DIR=/data
export PORT=8765  # must match ingress_port in config.yaml
bashio::log.info "Starting YouTube Cast..."
exec python3 -m app.main

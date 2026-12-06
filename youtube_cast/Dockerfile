ARG BUILD_FROM=brainicism/bgutil-ytdlp-pot-provider:2.0.2-node
FROM ${BUILD_FROM}

# The base image runs as "node"; the add-on needs root for /data.
USER root
ENTRYPOINT []

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 python3-venv ffmpeg jq tini ca-certificates \
        chromium xvfb x11vnc novnc fonts-liberation fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/*

# The yt-dlp plugin version must match the provider server (2.0.2).
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
        "bgutil-ytdlp-pot-provider==2.0.2"
ENV PATH="/opt/venv/bin:${PATH}"

COPY app /opt/app/app
COPY run.sh /run.sh
RUN chmod a+x /run.sh

WORKDIR /opt/app
ENTRYPOINT [ "/usr/bin/tini", "--" ]
CMD [ "/run.sh" ]

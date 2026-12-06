ARG BUILD_FROM
FROM ${BUILD_FROM}

RUN apk add --no-cache ffmpeg nodejs npm git

# PO-token provider (proof-of-origin tokens YouTube now requires). The yt-dlp
# plugin and the server must be the same version.
ARG BGUTIL_VERSION=1.2.2
RUN git clone --depth 1 --branch ${BGUTIL_VERSION} \
        https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server \
    && npm ci \
    && npx tsc \
    && npm prune --omit=dev

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
        "bgutil-ytdlp-pot-provider==${BGUTIL_VERSION}"

COPY app /opt/app/app
COPY run.sh /run.sh
RUN chmod a+x /run.sh

WORKDIR /opt/app
CMD [ "/run.sh" ]

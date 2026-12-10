FROM python:3.12-alpine

ARG BUILD_ARCH=amd64

RUN apk add --no-cache curl ca-certificates jq \
    && if [ "$BUILD_ARCH" = "aarch64" ]; then CF_ARCH="arm64"; else CF_ARCH="amd64"; fi \
    && curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_ARCH}" -o /usr/local/bin/cloudflared \
    && chmod +x /usr/local/bin/cloudflared

RUN apk add --no-cache ffmpeg

WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY tesla_bridge.py /app/
COPY run.sh /app/
RUN chmod a+x /app/run.sh

EXPOSE 8765
CMD [ "/app/run.sh" ]

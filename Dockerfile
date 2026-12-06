FROM python:3-alpine

LABEL org.opencontainers.image.source="https://github.com/Sloodmx/windscribe-port-renew" \
      org.opencontainers.image.description="Auto-renews Windscribe ephemeral port forwarding and keeps Gluetun and qBittorrent in sync" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    MODE=check \
    STATE_PATH=/data/state.json

WORKDIR /app
COPY renew_port.py /app/renew_port.py
COPY web/ /app/web/
VOLUME /data
EXPOSE 8787

CMD ["python", "/app/renew_port.py"]

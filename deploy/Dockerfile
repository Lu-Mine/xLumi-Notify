FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    XLUMI_NOTIFY_HOST=0.0.0.0 \
    XLUMI_NOTIFY_PORT=8787 \
    XLUMI_NOTIFY_DB=/data/xlumi-notify.sqlite3 \
    XLUMI_NOTIFY_CONFIG=/app/config/sources.json

WORKDIR /app

COPY xlumi_notify ./xlumi_notify
COPY config/sources.example.json ./config/sources.example.json

RUN useradd --create-home --uid 10001 notify \
    && mkdir -p /data \
    && chown -R notify:notify /app /data

USER notify
EXPOSE 8787
VOLUME ["/data"]

CMD ["python", "-m", "xlumi_notify", "serve"]

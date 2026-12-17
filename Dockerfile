# Multi-arch base image: builds natively on a Raspberry Pi (arm64 / armv7) and on x86.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    INBOX_SORTER_CONFIG=/data/config.yaml

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . \
    && useradd --uid 1000 --create-home sorter \
    && mkdir -p /data && chown sorter:sorter /data

USER sorter
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)" || exit 1
ENTRYPOINT ["inbox-sorter"]
CMD ["run"]

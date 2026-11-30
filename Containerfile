FROM docker.io/library/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MIGRATIONS_DIR=/app/migrations \
    HEALTH_HOST=0.0.0.0 \
    HEALTH_PORT=8080

WORKDIR /app

# Create a non-root user for container execution.
RUN groupadd --gid 10001 ariya \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin ariya

COPY pyproject.toml README.md ./
COPY src ./src
COPY migrations ./migrations

RUN pip install --no-cache-dir . \
    && chown -R ariya:ariya /app

USER ariya

EXPOSE 8080

STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-m", "ariya.healthcheck"]

ENTRYPOINT ["python", "-m", "ariya"]

FROM python:3.12.9-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    iptables \
    gosu \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid 10001 --create-home --shell /bin/sh appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright

COPY --chown=10001:10001 alembic.ini .
COPY --chown=10001:10001 migrations ./migrations
COPY --chown=10001:10001 seed.py .
COPY --chown=10001:10001 app ./app
COPY --chown=10001:10001 scripts ./scripts
RUN sed -i 's/\r$//' /app/scripts/crawler-entrypoint.sh \
    && chmod 0755 /app/scripts/crawler-entrypoint.sh \
    && chown -R 10001:10001 /app

USER 10001:10001
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/api/v1/health >/dev/null 2>&1 || exit 1

ENTRYPOINT ["/app/scripts/crawler-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

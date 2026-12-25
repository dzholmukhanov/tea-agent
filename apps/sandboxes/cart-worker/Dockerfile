FROM python:3.12-slim

ARG ASSISTANT_UID=10001
ARG ASSISTANT_GID=10001

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    HOST=0.0.0.0 \
    PORT=8005 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    CART_COOKIE_ROOT=/run/cart-worker/user_data_dir

RUN groupadd --gid "${ASSISTANT_GID}" appuser \
    && useradd --uid "${ASSISTANT_UID}" --gid "${ASSISTANT_GID}" --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --chown=${ASSISTANT_UID}:${ASSISTANT_GID} pyproject.toml ./
COPY --chown=${ASSISTANT_UID}:${ASSISTANT_GID} src ./src

RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 ca-certificates \
    && pip install --no-cache-dir . \
    && mkdir -p "${PLAYWRIGHT_BROWSERS_PATH}" /run/cart-worker/user_data_dir \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && chown -R "${ASSISTANT_UID}:${ASSISTANT_GID}" /app "${PLAYWRIGHT_BROWSERS_PATH}" /run/cart-worker

USER ${ASSISTANT_UID}:${ASSISTANT_GID}

EXPOSE 8005

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8005/health', timeout=3)"]

CMD ["python", "-m", "cart_worker.main"]

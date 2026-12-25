# Official multi-arch (linux/amd64, linux/arm64) Playwright Python image with
# pre-installed Chromium and OS dependencies in /ms-playwright.
FROM mcr.microsoft.com/playwright/python:v1.66.0-noble

ARG ASSISTANT_UID=10001
ARG ASSISTANT_GID=10001

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    HOST=0.0.0.0 \
    PORT=8005 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    CART_COOKIE_ROOT=/run/cart-worker/user_data_dir

RUN groupadd --gid "${ASSISTANT_GID}" appuser \
    && useradd --uid "${ASSISTANT_UID}" --gid "${ASSISTANT_GID}" --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --chown=${ASSISTANT_UID}:${ASSISTANT_GID} pyproject.toml ./
COPY --chown=${ASSISTANT_UID}:${ASSISTANT_GID} src ./src

RUN pip install --no-cache-dir --no-deps . \
    && mkdir -p /run/cart-worker/user_data_dir \
    && chown -R "${ASSISTANT_UID}:${ASSISTANT_GID}" /app /run/cart-worker

USER ${ASSISTANT_UID}:${ASSISTANT_GID}

EXPOSE 8005

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8005/health', timeout=3)"]

CMD ["python", "-m", "cart_worker.main"]

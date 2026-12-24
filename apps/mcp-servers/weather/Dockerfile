FROM python:3.12-slim

ARG ASSISTANT_UID=10001
ARG ASSISTANT_GID=10001

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    HOST=0.0.0.0 \
    PORT=8003

RUN groupadd --gid "${ASSISTANT_GID}" assistant \
    && useradd --uid "${ASSISTANT_UID}" --gid "${ASSISTANT_GID}" --create-home --shell /usr/sbin/nologin assistant

WORKDIR /app

COPY --chown=${ASSISTANT_UID}:${ASSISTANT_GID} pyproject.toml ./
COPY --chown=${ASSISTANT_UID}:${ASSISTANT_GID} src ./src

USER ${ASSISTANT_UID}:${ASSISTANT_GID}

EXPOSE 8003

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8003/health', timeout=3)"]

CMD ["python", "-m", "mcp_weather.main"]

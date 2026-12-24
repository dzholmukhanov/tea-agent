FROM python:3.12-slim

ARG ASSISTANT_UID=10001
ARG ASSISTANT_GID=10001

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8002 \
    TOKENS_DIR=/run/tokens \
    CALENDAR_TOKEN_PATH=/run/tokens/calendar.json \
    CALENDAR_ID=primary

RUN groupadd --gid "${ASSISTANT_GID}" appuser \
    && useradd --uid "${ASSISTANT_UID}" --gid "${ASSISTANT_GID}" --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY pyproject.toml ./
COPY mcp_calendar ./mcp_calendar

RUN pip install --no-cache-dir . \
    && chown -R "${ASSISTANT_UID}:${ASSISTANT_GID}" /app

USER ${ASSISTANT_UID}:${ASSISTANT_GID}

EXPOSE 8002

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8002/health', timeout=3)"

CMD ["python", "-m", "mcp_calendar.main"]

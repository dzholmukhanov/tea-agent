FROM python:3.12-slim

ARG ASSISTANT_UID=10001
ARG ASSISTANT_GID=10001

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    LANGSMITH_TRACING=false \
    LANGSMITH_GATEWAY="" \
    USERS_CONFIG_PATH=/config/users.yaml \
    SCHEDULES_CONFIG_PATH=/config/schedules.yaml \
    SKILLS_DIR=/data/skills \
    HITL_DB_PATH=/app/state/hitl.db

RUN groupadd --gid "${ASSISTANT_GID}" assistant \
    && useradd --uid "${ASSISTANT_UID}" --gid "${ASSISTANT_GID}" \
        --home-dir /app --shell /usr/sbin/nologin --no-create-home assistant \
    && mkdir -p /app/src /app/state \
    && chown -R "${ASSISTANT_UID}:${ASSISTANT_GID}" /app

WORKDIR /app/src

COPY pyproject.toml ./
COPY *.py ./

RUN pip install --no-cache-dir . \
    && chown -R "${ASSISTANT_UID}:${ASSISTANT_GID}" /app

WORKDIR /app

USER ${ASSISTANT_UID}:${ASSISTANT_GID}

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-m", "tea_assistant.main", "--healthcheck"]

ENTRYPOINT ["python", "-m", "tea_assistant.main"]

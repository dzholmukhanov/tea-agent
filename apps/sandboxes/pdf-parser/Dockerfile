FROM python:3.12-slim

ARG ASSISTANT_UID=10001
ARG ASSISTANT_GID=10001

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    HOME=/tmp \
    TMPDIR=/tmp \
    PDF_PARSER_INPUT_DIR=/tmp/input \
    PDF_PARSER_MAX_BYTES=20971520 \
    PDF_PARSER_MAX_PAGES=200

RUN groupadd --gid "${ASSISTANT_GID}" pdfparser \
    && useradd --uid "${ASSISTANT_UID}" --gid "${ASSISTANT_GID}" --no-create-home --home-dir /tmp --shell /usr/sbin/nologin pdfparser

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && chown -R "${ASSISTANT_UID}:${ASSISTANT_GID}" /app

USER ${ASSISTANT_UID}:${ASSISTANT_GID}

ENTRYPOINT ["python", "-m", "pdf_parser"]
CMD ["--stdin"]

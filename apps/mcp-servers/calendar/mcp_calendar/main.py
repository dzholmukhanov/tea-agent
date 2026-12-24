"""Entrypoint for the mcp-calendar HTTP server."""

from __future__ import annotations

import logging
import os

from mcp_calendar.backend import GoogleApiCalendarBackend
from mcp_calendar.server import create_server
from mcp_calendar.service import SERVICE_NAME, CalendarMCPService
from mcp_calendar.tokens import DEFAULT_CALENDAR_ID, SharedCalendarTokenLoader

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8002
DEFAULT_TOKENS_DIR = "/run/tokens"
DEFAULT_CREDENTIAL_PATH = "/run/tokens/calendar.json"


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host = os.environ.get("MCP_HOST", DEFAULT_HOST)
    port = int(os.environ.get("MCP_PORT", str(DEFAULT_PORT)))
    tokens_dir = os.environ.get("TOKENS_DIR", DEFAULT_TOKENS_DIR)
    token_path = os.environ.get("CALENDAR_TOKEN_PATH", DEFAULT_CREDENTIAL_PATH)
    calendar_id = os.environ.get("CALENDAR_ID", DEFAULT_CALENDAR_ID)

    loader = SharedCalendarTokenLoader(
        token_path,
        calendar_id=calendar_id,
        allowed_dir=tokens_dir,
    )
    backend = GoogleApiCalendarBackend()
    service = CalendarMCPService(loader, backend)
    server = create_server(host, port, service)

    logging.getLogger(__name__).info(
        "Starting %s on %s:%d (calendar_id=%s)",
        SERVICE_NAME,
        host,
        port,
        loader.calendar_id,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

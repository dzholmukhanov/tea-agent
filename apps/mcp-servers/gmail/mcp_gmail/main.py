"""Entrypoint for the mcp-gmail HTTP server."""

from __future__ import annotations

import logging
import os

from mcp_gmail.backend import GoogleApiGmailBackend
from mcp_gmail.server import create_server
from mcp_gmail.service import SERVICE_NAME, GmailMCPService
from mcp_gmail.tokens import PerUserTokenLoader

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8001
DEFAULT_TOKENS_DIR = "/run/tokens"


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host = os.environ.get("MCP_HOST", DEFAULT_HOST)
    port = int(os.environ.get("MCP_PORT", str(DEFAULT_PORT)))
    tokens_dir = os.environ.get("TOKENS_DIR", DEFAULT_TOKENS_DIR)

    loader = PerUserTokenLoader(tokens_dir)
    backend = GoogleApiGmailBackend()
    service = GmailMCPService(loader, backend)
    server = create_server(host, port, service)

    logging.getLogger(__name__).info(
        "Starting %s on %s:%d (tokens_dir=%s)",
        SERVICE_NAME,
        host,
        port,
        loader.tokens_dir,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

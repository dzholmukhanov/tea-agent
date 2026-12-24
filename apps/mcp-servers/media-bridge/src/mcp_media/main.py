"""CLI entrypoint for running the mcp-media HTTP server."""

from __future__ import annotations

import logging
import os

from mcp_media.client import DEFAULT_SEERR_URL, SeerrClient
from mcp_media.server import SERVICE_NAME, MediaMCPService, create_http_server


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8004"))
    seerr_url = os.environ.get("SEERR_URL", DEFAULT_SEERR_URL)
    seerr_api_key = os.environ.get("SEERR_API_KEY", "")

    client = SeerrClient(base_url=seerr_url, api_key=seerr_api_key)
    service = MediaMCPService(client=client)
    server = create_http_server(host=host, port=port, service=service)

    logging.getLogger(__name__).info(
        "Starting %s on %s:%s (seerr_url=%s, api_key_configured=%s)",
        SERVICE_NAME,
        host,
        port,
        seerr_url,
        bool(seerr_api_key.strip()),
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

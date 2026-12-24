"""CLI entrypoint for running the mcp-weather HTTP server."""

from __future__ import annotations

import logging
import os

from mcp_weather.providers import (
    DEFAULT_OPEN_METEO_URL,
    DEFAULT_PROVIDER_NAME,
    create_default_registry,
)
from mcp_weather.server import SERVICE_NAME, WeatherMCPService, create_http_server


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8003"))
    default_provider = os.environ.get("WEATHER_PROVIDER", DEFAULT_PROVIDER_NAME)
    open_meteo_url = os.environ.get("OPEN_METEO_URL", DEFAULT_OPEN_METEO_URL)

    registry = create_default_registry(
        default_provider=default_provider,
        open_meteo_url=open_meteo_url,
    )
    service = WeatherMCPService(registry=registry)
    server = create_http_server(host=host, port=port, service=service)

    logging.getLogger(__name__).info(
        "Starting %s on %s:%s (default_provider=%s)",
        SERVICE_NAME,
        host,
        port,
        registry.default_provider,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

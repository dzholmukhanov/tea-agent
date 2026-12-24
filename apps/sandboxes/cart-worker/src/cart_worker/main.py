"""CLI entrypoint for running the cart-worker sandbox HTTP server."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from cart_worker.browser import (
    BrowserSessionFactory,
    FakeBrowserSessionFactory,
    PlaywrightSessionFactory,
)
from cart_worker.recipes import create_default_registry
from cart_worker.server import SERVICE_NAME, CartWorkerMCPService, create_http_server

DEFAULT_COOKIE_ROOT = "/run/cart-worker/user_data_dir"
DEFAULT_PORT = 8005


def _parse_bool_env(name: str, *, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def build_service_from_env() -> CartWorkerMCPService:
    """Construct a CartWorkerMCPService configured from environment variables."""
    cookie_root = Path(os.environ.get("CART_COOKIE_ROOT", DEFAULT_COOKIE_ROOT))
    backend = os.environ.get("CART_BROWSER_BACKEND", "playwright").strip().lower()
    headless = _parse_bool_env("CART_HEADLESS", default=True)

    session_factory: BrowserSessionFactory
    if backend == "fake":
        session_factory = FakeBrowserSessionFactory(cookie_root)
    else:
        session_factory = PlaywrightSessionFactory(cookie_root, headless=headless)

    return CartWorkerMCPService(
        registry=create_default_registry(),
        session_factory=session_factory,
        cookie_root=cookie_root,
    )


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host = os.environ.get("HOST") or os.environ.get("MCP_HOST") or "0.0.0.0"  # noqa: S104
    port = int(os.environ.get("PORT") or os.environ.get("MCP_PORT") or str(DEFAULT_PORT))

    service = build_service_from_env()
    server = create_http_server(host=host, port=port, service=service)

    logging.getLogger(__name__).info(
        "Starting %s on %s:%s (stores=%s, cookie_root=%s)",
        SERVICE_NAME,
        host,
        port,
        service.registry.list_stores(),
        service.cookie_root,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

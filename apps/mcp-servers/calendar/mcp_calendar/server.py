"""Stdlib HTTP server implementing the shared tea-agent MCP HTTP protocol."""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlparse

from mcp_calendar.models import ToolError
from mcp_calendar.service import SERVICE_NAME, CalendarMCPService

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 1024 * 1024  # 1 MiB


class CalendarMCPHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying a CalendarMCPService instance."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        service: CalendarMCPService,
    ) -> None:
        self.service = service
        super().__init__(server_address, CalendarMCPRequestHandler)


class CalendarMCPRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for GET /health, GET /tools, and POST /tools/{tool_name}."""

    server: CalendarMCPHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise ToolError(400, "INVALID_ARGS", "Missing Content-Length header")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ToolError(400, "INVALID_ARGS", "Invalid Content-Length header") from exc
        if length < 0 or length > MAX_REQUEST_BYTES:
            raise ToolError(413, "PAYLOAD_TOO_LARGE", "Request payload exceeds size limit")

        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ToolError(400, "INVALID_ARGS", "Request body must be valid UTF-8 JSON") from exc

        if not isinstance(parsed, dict):
            raise ToolError(400, "INVALID_ARGS", "Request body must be a JSON object")
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/health":
            self._send_json(200, {"status": "ok", "service": SERVICE_NAME})
            return
        if path == "/tools":
            self._send_json(200, {"tools": self.server.service.list_tools()})
            return
        err = ToolError(404, "NOT_FOUND", f"Unknown endpoint: {path}")
        self._send_json(err.status_code, err.to_payload())

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        prefix = "/tools/"
        if not path.startswith(prefix) or len(path) <= len(prefix):
            err = ToolError(404, "NOT_FOUND", f"Unknown endpoint: {path}")
            self._send_json(err.status_code, err.to_payload())
            return

        tool_name = unquote(path[len(prefix) :])
        if "/" in tool_name:
            err = ToolError(404, "NOT_FOUND", f"Unknown tool: {tool_name}")
            self._send_json(err.status_code, err.to_payload())
            return

        try:
            body = self._read_json_body()
            result = self.server.service.call_tool(
                tool_name,
                body.get("context"),
                body.get("arguments"),
                hitl_approved=body.get("hitl_approved", False),
            )
        except ToolError as exc:
            self._send_json(exc.status_code, exc.to_payload())
            return
        except Exception:
            logger.exception("Unhandled error while invoking %s", tool_name)
            err = ToolError(500, "INTERNAL_ERROR", "Internal server error")
            self._send_json(err.status_code, err.to_payload())
            return

        self._send_json(200, {"ok": True, "result": result})


def create_server(
    host: str,
    port: int,
    service: CalendarMCPService,
) -> CalendarMCPHTTPServer:
    """Create a configured CalendarMCPHTTPServer ready for serve_forever()."""
    return CalendarMCPHTTPServer((host, port), service)

"""HTTP server implementing the shared tea-agent MCP protocol for mcp-weather."""

from __future__ import annotations

import json
import logging
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from mcp_weather.providers import (
    DEFAULT_FORECAST_HOURS,
    MAX_FORECAST_HOURS,
    MIN_FORECAST_HOURS,
    InvalidArgumentsError,
    UpstreamError,
    WeatherProviderRegistry,
    create_default_registry,
    validate_forecast_args,
)

LOGGER = logging.getLogger(__name__)

SERVICE_NAME = "mcp-weather"
VALID_CHAT_TYPES = frozenset({"private", "group", "scheduled"})
VALID_ORIGINS = frozenset({"user_message", "scheduled_job", "email_triage"})
MAX_REQUEST_BODY_BYTES = 64 * 1024

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "weather.get_forecast",
        "scope": "shared",
        "hitl_required": False,
        "description": (
            "Fetch an hourly weather forecast for the given coordinates using a registered "
            "weather provider (default: open-meteo)."
        ),
        "input_schema": {
            "type": "object",
            "required": ["latitude", "longitude"],
            "properties": {
                "latitude": {"type": "number", "minimum": -90, "maximum": 90},
                "longitude": {"type": "number", "minimum": -180, "maximum": 180},
                "hours": {
                    "type": "integer",
                    "minimum": MIN_FORECAST_HOURS,
                    "maximum": MAX_FORECAST_HOURS,
                    "default": DEFAULT_FORECAST_HOURS,
                },
                "provider": {"type": "string", "default": "open-meteo"},
            },
        },
    }
]


class ForbiddenError(Exception):
    """Raised when the caller execution context is missing or unauthorized."""


class ToolNotFoundError(Exception):
    """Raised when a requested MCP tool name is unknown."""


def validate_shared_context(context: Any) -> dict[str, Any]:
    """Validate the execution context for shared-scope tools."""
    if not isinstance(context, dict):
        raise ForbiddenError("Missing or invalid execution context")

    chat_type = context.get("chat_type")
    if chat_type not in VALID_CHAT_TYPES:
        raise ForbiddenError(f"Invalid or unauthorized chat_type: {chat_type!r}")

    origin = context.get("origin")
    if origin not in VALID_ORIGINS:
        raise ForbiddenError(f"Invalid or unauthorized origin: {origin!r}")

    user_id = context.get("user_id")
    if not isinstance(user_id, str) or not user_id.strip():
        raise ForbiddenError("Execution context requires a non-empty 'user_id'")

    return context


class WeatherMCPService:
    """Core tool dispatcher for mcp-weather."""

    def __init__(self, registry: WeatherProviderRegistry | None = None) -> None:
        self.registry = registry or create_default_registry()

    def list_tools(self) -> list[dict[str, Any]]:
        tools = [dict(tool) for tool in TOOL_DEFINITIONS]
        for tool in tools:
            if tool["name"] == "weather.get_forecast":
                tool["providers"] = self.registry.list_providers()
                tool["default_provider"] = self.registry.default_provider
        return tools

    def invoke(
        self,
        tool_name: str,
        *,
        context: Any,
        arguments: Any,
        hitl_approved: bool = False,
    ) -> dict[str, Any]:
        _ = hitl_approved  # weather.get_forecast is read-only and never requires HITL
        if tool_name != "weather.get_forecast":
            raise ToolNotFoundError(f"Unknown tool: {tool_name!r}")

        validate_shared_context(context)

        latitude, longitude, hours, provider_name = validate_forecast_args(
            arguments,
            default_provider=self.registry.default_provider,
        )
        provider = self.registry.get(provider_name)
        forecast = provider.get_forecast(latitude=latitude, longitude=longitude, hours=hours)
        return forecast.to_dict()


class WeatherHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server holding a WeatherMCPService instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], service: WeatherMCPService) -> None:
        self.service = service
        super().__init__(server_address, WeatherRequestHandler)


class WeatherRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for /health, /tools, and /tools/{tool_name}."""

    server: WeatherHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        LOGGER.info("%s - %s", self.address_string(), format % args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _send_error(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"ok": False, "error": {"code": code, "message": message}})

    def _read_json_body(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise InvalidArgumentsError("Missing Content-Length header")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise InvalidArgumentsError("Invalid Content-Length header") from exc
        if length < 0 or length > MAX_REQUEST_BODY_BYTES:
            raise InvalidArgumentsError(
                f"Request body must be between 0 and {MAX_REQUEST_BODY_BYTES} bytes"
            )

        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidArgumentsError("Request body must be valid UTF-8 JSON") from exc

        if not isinstance(payload, dict):
            raise InvalidArgumentsError("Request body must be a JSON object")
        return payload

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"status": "ok", "service": SERVICE_NAME})
            return
        if path == "/tools":
            self._send_json(HTTPStatus.OK, {"tools": self.server.service.list_tools()})
            return
        self._send_error(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"Unknown endpoint: {path}")

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        prefix = "/tools/"
        if not path.startswith(prefix) or len(path) <= len(prefix):
            self._send_error(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"Unknown endpoint: {path}")
            return

        tool_name = urllib.parse.unquote(path[len(prefix) :])
        try:
            body = self._read_json_body()
            result = self.server.service.invoke(
                tool_name,
                context=body.get("context"),
                arguments=body.get("arguments", {}),
                hitl_approved=bool(body.get("hitl_approved", False)),
            )
        except ToolNotFoundError as exc:
            self._send_error(HTTPStatus.NOT_FOUND, "NOT_FOUND", str(exc))
            return
        except ForbiddenError as exc:
            self._send_error(HTTPStatus.FORBIDDEN, "FORBIDDEN", str(exc))
            return
        except InvalidArgumentsError as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, "INVALID_ARGS", str(exc))
            return
        except UpstreamError as exc:
            self._send_error(HTTPStatus.BAD_GATEWAY, "UPSTREAM_ERROR", str(exc))
            return

        self._send_json(HTTPStatus.OK, {"ok": True, "result": result})


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8003,
    *,
    service: WeatherMCPService | None = None,
) -> WeatherHTTPServer:
    """Create a configured WeatherHTTPServer instance."""
    return WeatherHTTPServer((host, port), service or WeatherMCPService())

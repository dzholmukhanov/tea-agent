"""HTTP server implementing the shared tea-agent MCP protocol for mcp-media."""

from __future__ import annotations

import json
import logging
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from mcp_media.client import (
    MAX_QUERY_LENGTH,
    MAX_RELEASE_YEAR,
    MIN_RELEASE_YEAR,
    InvalidArgumentsError,
    SeerrClient,
    UpstreamError,
    validate_request_movie_args,
    validate_search_movies_args,
)

LOGGER = logging.getLogger(__name__)

SERVICE_NAME = "mcp-media"
VALID_CHAT_TYPES = frozenset({"private", "group", "scheduled"})
VALID_ORIGINS = frozenset({"user_message", "scheduled_job", "email_triage"})
MAX_REQUEST_BODY_BYTES = 64 * 1024

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "media.search_movies",
        "scope": "shared",
        "hitl_required": False,
        "description": "Search movies through the scoped Seerr REST API.",
        "input_schema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_LENGTH},
                "year": {
                    "type": "integer",
                    "minimum": MIN_RELEASE_YEAR,
                    "maximum": MAX_RELEASE_YEAR,
                },
            },
        },
    },
    {
        "name": "media.request_movie",
        "scope": "shared",
        "hitl_required": False,
        "description": "Request a movie by TMDB ID through the scoped Seerr REST API.",
        "input_schema": {
            "type": "object",
            "required": ["tmdb_id"],
            "properties": {
                "tmdb_id": {"type": "integer", "minimum": 1},
            },
        },
    },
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


class MediaMCPService:
    """Core tool dispatcher for mcp-media."""

    def __init__(self, client: SeerrClient) -> None:
        self.client = client

    def list_tools(self) -> list[dict[str, Any]]:
        return [dict(tool) for tool in TOOL_DEFINITIONS]

    def invoke(
        self,
        tool_name: str,
        *,
        context: Any,
        arguments: Any,
        hitl_approved: bool = False,
    ) -> dict[str, Any]:
        _ = hitl_approved  # Scoped Seerr movie search/request tools do not require HITL
        if tool_name not in {"media.search_movies", "media.request_movie"}:
            raise ToolNotFoundError(f"Unknown tool: {tool_name!r}")

        validate_shared_context(context)

        if tool_name == "media.search_movies":
            query, year = validate_search_movies_args(arguments)
            results = self.client.search_movies(query=query, year=year)
            return {"results": [movie.to_dict() for movie in results]}

        tmdb_id = validate_request_movie_args(arguments)
        req_result = self.client.request_movie(tmdb_id=tmdb_id)
        return req_result.to_dict()


class MediaHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server holding a MediaMCPService instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], service: MediaMCPService) -> None:
        self.service = service
        super().__init__(server_address, MediaRequestHandler)


class MediaRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for /health, /tools, and /tools/{tool_name}."""

    server: MediaHTTPServer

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
    port: int = 8004,
    *,
    service: MediaMCPService,
) -> MediaHTTPServer:
    """Create a configured MediaHTTPServer instance."""
    return MediaHTTPServer((host, port), service)

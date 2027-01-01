"""HTTP client for the shared tea-agent MCP server protocol.

Protocol (shared across ``assistant``, ``mcp-google``, and ``mcp-services``):
- ``GET /health`` -> ``200 {"status": "ok", "service": "<name>"}``
- ``GET /tools`` -> ``200 {"tools": [{"name": "...", "scope": "personal"|"shared", ...}]}``
- ``POST /tools/{tool_name}`` with JSON
  ``{"context": {...}, "arguments": {...}, "hitl_approved": false}``
  -> ``200 {"ok": true, "result": {...}}``
  or error ``{"ok": false, "error": {"code": "...", "message": "..."}}``
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from .auth import ExecutionContext, ToolDefinition

logger = logging.getLogger(__name__)

DEFAULT_MCP_ENDPOINTS: dict[str, str] = {
    "gmail": "http://mcp-gmail:8001",
    "calendar": "http://mcp-calendar:8002",
    "weather": "http://mcp-weather:8003",
    "media": "http://mcp-media:8004",
}

MCP_ENV_VARS: dict[str, str] = {
    "gmail": "MCP_GMAIL_URL",
    "calendar": "MCP_CALENDAR_URL",
    "weather": "MCP_WEATHER_URL",
    "media": "MCP_MEDIA_URL",
}

OPTIONAL_MCP_ENV_VARS: dict[str, str] = {
    "cart": "MCP_CART_URL",
}

KNOWN_MCP_SERVERS: frozenset[str] = frozenset(DEFAULT_MCP_ENDPOINTS) | frozenset(
    OPTIONAL_MCP_ENV_VARS
)


def parse_enabled_mcp_servers(raw: str | None) -> set[str] | None:
    """Parse ``ENABLED_MCP_SERVERS`` into a normalized set of server names.

    Returns ``None`` when unset, empty, ``"all"``, or ``"*"`` (meaning enable
    all default MCP servers plus any configured optional servers). Returns an
    empty set when explicitly set to ``"none"``.
    """
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped or stripped.lower() in {"all", "*"}:
        return None
    if stripped.lower() == "none":
        return set()

    selected: set[str] = set()
    unknown: list[str] = []
    for token in stripped.split(","):
        name = token.strip().lower()
        if not name:
            continue
        if name.startswith("mcp-"):
            name = name[len("mcp-") :]
        if name not in KNOWN_MCP_SERVERS:
            unknown.append(name)
        else:
            selected.add(name)

    if unknown:
        raise ValueError(
            f"Unsupported server(s) in ENABLED_MCP_SERVERS: {', '.join(sorted(unknown))}. "
            f"Expected a comma-separated subset of {sorted(KNOWN_MCP_SERVERS)} (or 'all'/'none')."
        )
    return selected


class MCPError(RuntimeError):
    """Base error raised for failed MCP HTTP calls."""

    def __init__(self, message: str, *, code: str = "MCP_ERROR", status_code: int = 500) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class MCPForbiddenError(MCPError):
    """Raised when an MCP server rejects an unauthorized request (HTTP 403)."""


class MCPHITLRequiredError(MCPError):
    """Raised when an MCP server requires human approval (HTTP 428)."""


class MCPInvalidArgsError(MCPError):
    """Raised when an MCP server rejects invalid tool arguments (HTTP 400)."""


@dataclass(frozen=True)
class TransportResponse:
    """Raw HTTP response returned by an ``HTTPTransport``."""

    status_code: int
    body: bytes


class HTTPTransport(Protocol):
    """Injectable HTTP transport interface for offline unit testing."""

    def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> TransportResponse: ...


class StdlibHTTPTransport:
    """Zero-dependency HTTP/HTTPS transport built on ``http.client``."""

    def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> TransportResponse:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(f"Unsupported or invalid MCP URL: {url!r}")

        conn_cls = (
            http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        )
        conn = conn_cls(parsed.hostname, parsed.port, timeout=timeout)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        req_headers = dict(headers or {})
        try:
            conn.request(method.upper(), path, body=body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            return TransportResponse(status_code=resp.status, body=data)
        except OSError as exc:
            raise MCPError(f"Network error calling {url}: {exc}", code="NETWORK_ERROR") from exc
        finally:
            conn.close()


def _raise_for_mcp_error(status_code: int, payload: dict[str, Any] | None, raw_text: str) -> None:
    error_obj = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error_obj, dict):
        code = str(error_obj.get("code", "MCP_ERROR"))
        message = str(error_obj.get("message", raw_text or "MCP request failed"))
    else:
        code = "MCP_ERROR"
        message = raw_text or f"MCP server returned HTTP {status_code}"

    if status_code == 403 or code == "FORBIDDEN":
        raise MCPForbiddenError(message, code=code, status_code=status_code)
    if status_code == 428 or code == "HITL_REQUIRED":
        raise MCPHITLRequiredError(message, code=code, status_code=status_code)
    if status_code == 400 or code == "INVALID_ARGS":
        raise MCPInvalidArgsError(message, code=code, status_code=status_code)
    raise MCPError(message, code=code, status_code=status_code)


class MCPClient:
    """Client for a single internal MCP HTTP server."""

    def __init__(
        self,
        base_url: str,
        *,
        server_name: str = "",
        transport: HTTPTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(f"Invalid MCP server base_url: {base_url!r}")
        self._base_url = base_url.rstrip("/")
        self._server_name = server_name
        self._transport = transport or StdlibHTTPTransport()
        self._timeout = timeout

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def server_name(self) -> str:
        return self._server_name

    def _decode_json(self, response: TransportResponse) -> tuple[dict[str, Any] | None, str]:
        text = response.body.decode("utf-8", errors="replace")
        if not text.strip():
            return None, text
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return None, text
        return (parsed if isinstance(parsed, dict) else None), text

    def health(self) -> dict[str, Any]:
        resp = self._transport.request(
            "GET",
            f"{self._base_url}/health",
            headers={"Accept": "application/json"},
            timeout=self._timeout,
        )
        payload, text = self._decode_json(resp)
        if resp.status_code != 200 or payload is None:
            _raise_for_mcp_error(resp.status_code, payload, text)
        return payload

    def list_tools(self) -> list[ToolDefinition]:
        resp = self._transport.request(
            "GET",
            f"{self._base_url}/tools",
            headers={"Accept": "application/json"},
            timeout=self._timeout,
        )
        payload, text = self._decode_json(resp)
        if resp.status_code != 200 or payload is None:
            _raise_for_mcp_error(resp.status_code, payload, text)

        raw_tools = payload.get("tools")
        if not isinstance(raw_tools, list):
            raise MCPError("MCP /tools response missing 'tools' list", code="INVALID_RESPONSE")
        return [
            ToolDefinition.from_dict(item, server=self._server_name)
            for item in raw_tools
            if isinstance(item, dict)
        ]

    def call_tool(
        self,
        tool_name: str,
        context: ExecutionContext,
        arguments: dict[str, Any],
        *,
        hitl_approved: bool = False,
    ) -> dict[str, Any]:
        encoded_name = quote(tool_name, safe=".-_")
        envelope = {
            "context": context.to_dict(),
            "arguments": dict(arguments),
            "hitl_approved": bool(hitl_approved),
        }
        body = json.dumps(envelope, sort_keys=True).encode("utf-8")
        resp = self._transport.request(
            "POST",
            f"{self._base_url}/tools/{encoded_name}",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=self._timeout,
        )
        payload, text = self._decode_json(resp)
        if resp.status_code != 200 or payload is None or payload.get("ok") is not True:
            _raise_for_mcp_error(resp.status_code, payload, text)

        result = payload.get("result")
        if not isinstance(result, dict):
            return {"value": result}
        return result


class MCPToolRegistry:
    """Routes tool discovery and execution across all internal MCP servers."""

    def __init__(
        self,
        clients: Mapping[str, MCPClient] | None = None,
        *,
        transport: HTTPTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        if clients is not None:
            self._clients = dict(clients)
        else:
            self._clients = {
                name: MCPClient(url, server_name=name, transport=transport, timeout=timeout)
                for name, url in DEFAULT_MCP_ENDPOINTS.items()
            }
        self._tool_to_server: dict[str, str] = {}
        self._tools: dict[str, ToolDefinition] = {}

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        transport: HTTPTransport | None = None,
        timeout: float = 15.0,
    ) -> MCPToolRegistry:
        source = os.environ if env is None else env
        enabled = parse_enabled_mcp_servers(source.get("ENABLED_MCP_SERVERS"))
        clients: dict[str, MCPClient] = {}
        for server_name, default_url in DEFAULT_MCP_ENDPOINTS.items():
            if enabled is not None and server_name not in enabled:
                continue
            env_key = MCP_ENV_VARS[server_name]
            url = source.get(env_key, "").strip() or default_url
            clients[server_name] = MCPClient(
                url,
                server_name=server_name,
                transport=transport,
                timeout=timeout,
            )
        for server_name, env_key in OPTIONAL_MCP_ENV_VARS.items():
            if enabled is not None and server_name not in enabled:
                continue
            opt_url = source.get(env_key, "").strip()
            if opt_url:
                clients[server_name] = MCPClient(
                    opt_url,
                    server_name=server_name,
                    transport=transport,
                    timeout=timeout,
                )
        return cls(clients=clients)

    @property
    def clients(self) -> dict[str, MCPClient]:
        return dict(self._clients)

    def register_tools(self, server_name: str, tools: Sequence[ToolDefinition]) -> None:
        for tool in tools:
            resolved_server = server_name or tool.server
            self._tool_to_server[tool.name] = resolved_server
            self._tools[tool.name] = ToolDefinition(
                name=tool.name,
                scope=tool.scope,
                description=tool.description,
                server=resolved_server,
                input_schema=tool.input_schema,
            )

    def discover_tools(
        self,
        *,
        ignore_unreachable: bool = False,
        retries: int = 1,
        retry_delay: float = 0.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> list[ToolDefinition]:
        attempts = max(1, int(retries))
        pending: list[tuple[str, MCPClient]] = list(self._clients.items())
        discovered: list[ToolDefinition] = []

        for attempt in range(attempts):
            still_pending: list[tuple[str, MCPClient]] = []
            for server_name, client in pending:
                try:
                    server_tools = client.list_tools()
                except MCPError as exc:
                    if attempt + 1 < attempts:
                        still_pending.append((server_name, client))
                        continue
                    if not ignore_unreachable:
                        raise
                    logger.warning(
                        "MCP server %s (%s) unreachable during tool discovery: %s",
                        server_name,
                        client.base_url,
                        exc,
                    )
                    continue
                self.register_tools(server_name, server_tools)
                discovered.extend(server_tools)
                logger.info(
                    "Discovered %d tool(s) from MCP server %s: %s",
                    len(server_tools),
                    server_name,
                    ", ".join(t.name for t in server_tools) or "(none)",
                )
            if not still_pending:
                break
            pending = still_pending
            if retry_delay > 0:
                sleep_fn(retry_delay)

        return discovered

    def all_tools(self) -> list[ToolDefinition]:
        return list(self._tools.values())

    def resolve_server(self, tool_name: str) -> str:
        if tool_name in self._tool_to_server:
            return self._tool_to_server[tool_name]
        prefix = tool_name.split(".", 1)[0]
        if prefix in self._clients:
            return prefix
        raise MCPError(f"No MCP server registered for tool {tool_name!r}", code="UNKNOWN_TOOL")

    def call_tool(
        self,
        tool_name: str,
        context: ExecutionContext,
        arguments: dict[str, Any],
        *,
        hitl_approved: bool = False,
    ) -> dict[str, Any]:
        server_name = self.resolve_server(tool_name)
        client = self._clients.get(server_name)
        if client is None:
            raise MCPError(f"MCP server {server_name!r} is not configured", code="UNKNOWN_SERVER")
        return client.call_tool(
            tool_name,
            context,
            arguments,
            hitl_approved=hitl_approved,
        )

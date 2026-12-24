"""Stdlib HTTP server implementing the shared tea-agent MCP protocol for cart-worker."""

from __future__ import annotations

import json
import logging
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from cart_worker.browser import BrowserSessionFactory, FakeBrowserSessionFactory
from cart_worker.models import (
    BrowserSessionError,
    ForbiddenError,
    HITLRequiredError,
    InvalidArgumentsError,
    PreCheckoutViolationError,
    ToolNotFoundError,
    validate_populate_cart_args,
)
from cart_worker.recipes import CartWorkerRunner, RecipeRegistry, create_default_registry

LOGGER = logging.getLogger(__name__)

SERVICE_NAME = "cart-worker"
TOOL_NAME = "cart.populate_cart"
VALID_CHAT_TYPES = frozenset({"private", "group", "scheduled"})
VALID_ORIGINS = frozenset({"user_message", "scheduled_job", "email_triage"})
MAX_REQUEST_BODY_BYTES = 128 * 1024

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": TOOL_NAME,
        "scope": "shared",
        "hitl_required": True,
        "hitl_policy": "always",
        "description": (
            "Populate an online shopping cart for a registered store using a structured item list. "
            "Always requires explicit human approval, stops before checkout, returns a checkout "
            "URL, and never accepts payment or credential details."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["store", "items"],
            "properties": {
                "store": {"type": "string"},
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name", "quantity"],
                        "properties": {
                            "name": {"type": "string"},
                            "quantity": {"type": "number", "exclusiveMinimum": 0},
                            "unit": {"type": "string"},
                            "notes": {"type": "string"},
                        },
                    },
                },
            },
        },
    }
]


def validate_shared_context(context: Any) -> dict[str, Any]:
    """Validate the execution context for shared-scope sandbox tools."""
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


class CartWorkerMCPService:
    """Core MCP tool dispatcher enforcing strict HITL and pre-checkout invariants."""

    def __init__(
        self,
        *,
        registry: RecipeRegistry | None = None,
        session_factory: BrowserSessionFactory | None = None,
        cookie_root: Path | str = "/run/cart-worker/user_data_dir",
    ) -> None:
        self.registry = registry or create_default_registry()
        self.cookie_root = Path(cookie_root)
        self.session_factory = session_factory or FakeBrowserSessionFactory(self.cookie_root)
        self.runner = CartWorkerRunner(
            registry=self.registry,
            session_factory=self.session_factory,
            cookie_root=self.cookie_root,
        )

    def list_tools(self) -> list[dict[str, Any]]:
        tools = [dict(tool) for tool in TOOL_DEFINITIONS]
        for tool in tools:
            if tool["name"] == TOOL_NAME:
                tool["stores"] = self.registry.list_stores()
        return tools

    def invoke(
        self,
        tool_name: str,
        *,
        context: Any,
        arguments: Any,
        hitl_approved: Any = False,
    ) -> dict[str, Any]:
        if tool_name != TOOL_NAME:
            raise ToolNotFoundError(f"Unknown tool: {tool_name!r}")

        if not isinstance(hitl_approved, bool):
            raise InvalidArgumentsError("Request field 'hitl_approved' must be a boolean")

        validate_shared_context(context)
        request = validate_populate_cart_args(arguments)

        # Hard HITL invariant: cart.populate_cart ALWAYS requires explicit human approval.
        if hitl_approved is not True:
            raise HITLRequiredError(
                "cart.populate_cart requires explicit human approval before executing "
                "store automation"
            )

        result = self.runner.run(request)
        return result.to_dict()


class CartWorkerHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server holding a CartWorkerMCPService instance."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        service: CartWorkerMCPService,
    ) -> None:
        self.service = service
        super().__init__(server_address, CartWorkerRequestHandler)


class CartWorkerRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for GET /health, GET /tools, and POST /tools/cart.populate_cart."""

    server: CartWorkerHTTPServer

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
        if "/" in tool_name:
            self._send_error(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"Unknown tool: {tool_name}")
            return

        try:
            body = self._read_json_body()
            result = self.server.service.invoke(
                tool_name,
                context=body.get("context"),
                arguments=body.get("arguments"),
                hitl_approved=body.get("hitl_approved", False),
            )
        except ToolNotFoundError as exc:
            self._send_error(HTTPStatus.NOT_FOUND, "NOT_FOUND", str(exc))
            return
        except ForbiddenError as exc:
            self._send_error(HTTPStatus.FORBIDDEN, "FORBIDDEN", str(exc))
            return
        except HITLRequiredError as exc:
            self._send_error(HTTPStatus.PRECONDITION_REQUIRED, "HITL_REQUIRED", str(exc))
            return
        except InvalidArgumentsError as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, "INVALID_ARGS", str(exc))
            return
        except PreCheckoutViolationError as exc:
            self._send_error(HTTPStatus.FORBIDDEN, "PRE_CHECKOUT_VIOLATION", str(exc))
            return
        except BrowserSessionError as exc:
            self._send_error(HTTPStatus.BAD_GATEWAY, "BROWSER_ERROR", str(exc))
            return

        self._send_json(HTTPStatus.OK, {"ok": True, "result": result})


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8005,
    *,
    service: CartWorkerMCPService | None = None,
) -> CartWorkerHTTPServer:
    """Create a configured CartWorkerHTTPServer instance."""
    return CartWorkerHTTPServer((host, port), service or CartWorkerMCPService())

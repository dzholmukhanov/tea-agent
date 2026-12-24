"""Tool dispatch, defense-in-depth authorization, and contract validation for mcp-gmail."""

from __future__ import annotations

from typing import Any

from mcp_gmail.backend import GmailBackend, GmailBackendError
from mcp_gmail.models import ExecutionContext, ToolError
from mcp_gmail.tokens import (
    PerUserTokenLoader,
    TokenIsolationError,
    TokenLoadError,
    TokenScopeError,
    UserOAuthToken,
)

SERVICE_NAME = "mcp-gmail"

TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "gmail.list_messages",
        "scope": "personal",
        "hitl_required": False,
        "description": "List messages in the authenticated user's mailbox.",
        "input_schema": {
            "type": "object",
            "required": ["user_id"],
            "properties": {
                "user_id": {"type": "string"},
                "query": {"type": "string"},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                "label_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "gmail.get_message",
        "scope": "personal",
        "hitl_required": False,
        "description": "Fetch full text of a message (always marked untrusted: true).",
        "input_schema": {
            "type": "object",
            "required": ["user_id", "message_id"],
            "properties": {
                "user_id": {"type": "string"},
                "message_id": {"type": "string"},
            },
        },
    },
    {
        "name": "gmail.manage_labels",
        "scope": "personal",
        "hitl_required": False,
        "description": "Add or remove labels on a message.",
        "input_schema": {
            "type": "object",
            "required": ["user_id", "message_id"],
            "properties": {
                "user_id": {"type": "string"},
                "message_id": {"type": "string"},
                "add_labels": {"type": "array", "items": {"type": "string"}},
                "remove_labels": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "gmail.create_draft",
        "scope": "personal",
        "hitl_required": False,
        "description": "Create an email draft (drafts only; never dispatches mail).",
        "input_schema": {
            "type": "object",
            "required": ["user_id", "to", "subject", "body"],
            "properties": {
                "user_id": {"type": "string"},
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
                "reply_to_message_id": {"type": "string"},
            },
        },
    },
)

KNOWN_TOOLS: frozenset[str] = frozenset(tool["name"] for tool in TOOL_DEFINITIONS)


def _require_non_empty_str(arguments: dict[str, Any], field: str) -> str:
    value = arguments.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ToolError(400, "INVALID_ARGS", f"Argument '{field}' must be a non-empty string")
    return value


def _require_header_safe_str(
    arguments: dict[str, Any],
    field: str,
    *,
    allow_empty: bool = False,
) -> str:
    value = arguments.get(field)
    if not isinstance(value, str):
        raise ToolError(400, "INVALID_ARGS", f"Argument '{field}' must be a string")
    if not allow_empty and not value.strip():
        raise ToolError(400, "INVALID_ARGS", f"Argument '{field}' must be a non-empty string")
    if "\r" in value or "\n" in value:
        raise ToolError(
            400,
            "INVALID_ARGS",
            f"Argument '{field}' must not contain newline characters",
        )
    return value


def _optional_str_list(arguments: dict[str, Any], field: str) -> list[str] | None:
    if field not in arguments or arguments[field] is None:
        return None
    raw = arguments[field]
    if not isinstance(raw, list) or not all(isinstance(item, str) and item.strip() for item in raw):
        raise ToolError(
            400,
            "INVALID_ARGS",
            f"Argument '{field}' must be a list of non-empty strings",
        )
    return list(raw)


class GmailMCPService:
    """Enforces personal-scope isolation and executes Gmail MCP tools."""

    def __init__(self, token_loader: PerUserTokenLoader, backend: GmailBackend) -> None:
        self._token_loader = token_loader
        self._backend = backend

    @staticmethod
    def list_tools() -> list[dict[str, Any]]:
        return [dict(tool) for tool in TOOL_DEFINITIONS]

    def _authorize_and_load_token(
        self,
        context: ExecutionContext,
        arguments: dict[str, Any],
    ) -> UserOAuthToken:
        # Defense-in-depth rule 1: personal Gmail tools are private DMs only.
        if context.chat_type != "private":
            raise ToolError(
                403,
                "FORBIDDEN",
                f"Personal Gmail tools are forbidden in chat_type={context.chat_type!r}; "
                "private DM context required",
            )

        # Defense-in-depth rule 2: caller must request only their own user_id.
        requested_user_id = arguments.get("user_id")
        if not isinstance(requested_user_id, str) or not requested_user_id.strip():
            raise ToolError(400, "INVALID_ARGS", "Argument 'user_id' must be a non-empty string")

        if context.user_id != requested_user_id:
            raise ToolError(
                403,
                "FORBIDDEN",
                "Cross-user access forbidden: context.user_id must match arguments.user_id",
            )

        try:
            return self._token_loader.load(requested_user_id)
        except (TokenIsolationError, TokenScopeError) as exc:
            raise ToolError(403, "FORBIDDEN", str(exc)) from exc
        except TokenLoadError as exc:
            raise ToolError(403, "FORBIDDEN", str(exc)) from exc

    def call_tool(
        self,
        tool_name: str,
        raw_context: Any,
        raw_arguments: Any,
        *,
        hitl_approved: bool = False,
    ) -> dict[str, Any]:
        if tool_name not in KNOWN_TOOLS:
            raise ToolError(404, "NOT_FOUND", f"Unknown tool: {tool_name}")

        if not isinstance(hitl_approved, bool):
            raise ToolError(400, "INVALID_ARGS", "Request field 'hitl_approved' must be a boolean")

        context = ExecutionContext.from_dict(raw_context)
        if not isinstance(raw_arguments, dict):
            raise ToolError(400, "INVALID_ARGS", "Request field 'arguments' must be an object")

        token = self._authorize_and_load_token(context, raw_arguments)

        try:
            if tool_name == "gmail.list_messages":
                return self._handle_list_messages(token, raw_arguments)
            if tool_name == "gmail.get_message":
                return self._handle_get_message(token, raw_arguments)
            if tool_name == "gmail.manage_labels":
                return self._handle_manage_labels(token, raw_arguments)
            if tool_name == "gmail.create_draft":
                return self._handle_create_draft(token, raw_arguments)
        except GmailBackendError as exc:
            raise ToolError(502, "UPSTREAM_ERROR", str(exc)) from exc

        raise ToolError(404, "NOT_FOUND", f"Unknown tool: {tool_name}")

    def _handle_list_messages(
        self,
        token: UserOAuthToken,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        query = arguments.get("query")
        if query is not None and not isinstance(query, str):
            raise ToolError(400, "INVALID_ARGS", "Argument 'query' must be a string")

        max_results = arguments.get("max_results", 10)
        if isinstance(max_results, bool) or not isinstance(max_results, int):
            raise ToolError(400, "INVALID_ARGS", "Argument 'max_results' must be an integer")
        if max_results < 1 or max_results > 100:
            raise ToolError(400, "INVALID_ARGS", "Argument 'max_results' must be between 1 and 100")

        label_ids = _optional_str_list(arguments, "label_ids")
        messages = self._backend.list_messages(
            token,
            query=query,
            max_results=max_results,
            label_ids=label_ids,
        )
        normalized = [
            {
                "id": str(msg["id"]),
                "thread_id": str(msg["thread_id"]),
                "subject": str(msg["subject"]),
                "sender": str(msg["sender"]),
                "date": str(msg["date"]),
                "snippet": str(msg["snippet"]),
                "labels": [str(lbl) for lbl in msg.get("labels", [])],
            }
            for msg in messages
        ]
        return {"messages": normalized}

    def _handle_get_message(
        self,
        token: UserOAuthToken,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        message_id = _require_non_empty_str(arguments, "message_id")
        msg = self._backend.get_message(token, message_id=message_id)
        # Contract invariant: email content is ALWAYS marked untrusted: true.
        return {
            "id": str(msg["id"]),
            "thread_id": str(msg["thread_id"]),
            "subject": str(msg["subject"]),
            "sender": str(msg["sender"]),
            "date": str(msg["date"]),
            "body_text": str(msg["body_text"]),
            "untrusted": True,
        }

    def _handle_manage_labels(
        self,
        token: UserOAuthToken,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        message_id = _require_non_empty_str(arguments, "message_id")
        add_labels = _optional_str_list(arguments, "add_labels")
        remove_labels = _optional_str_list(arguments, "remove_labels")
        if not add_labels and not remove_labels:
            raise ToolError(
                400,
                "INVALID_ARGS",
                "At least one of 'add_labels' or 'remove_labels' must be non-empty",
            )
        result = self._backend.manage_labels(
            token,
            message_id=message_id,
            add_labels=add_labels,
            remove_labels=remove_labels,
        )
        return {
            "message_id": str(result["message_id"]),
            "labels": [str(lbl) for lbl in result.get("labels", [])],
        }

    def _handle_create_draft(
        self,
        token: UserOAuthToken,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        to = _require_header_safe_str(arguments, "to")
        subject = _require_header_safe_str(arguments, "subject", allow_empty=True)
        body = arguments.get("body")
        if not isinstance(body, str):
            raise ToolError(400, "INVALID_ARGS", "Argument 'body' must be a string")

        reply_to = arguments.get("reply_to_message_id")
        if reply_to is not None and (not isinstance(reply_to, str) or not reply_to.strip()):
            raise ToolError(
                400,
                "INVALID_ARGS",
                "Argument 'reply_to_message_id' must be a non-empty string when provided",
            )

        result = self._backend.create_draft(
            token,
            to=to,
            subject=subject,
            body=body,
            reply_to_message_id=reply_to,
        )
        return {
            "draft_id": str(result["draft_id"]),
            "message_id": str(result["message_id"]),
        }

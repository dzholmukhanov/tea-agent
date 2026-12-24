"""Tool dispatch, HITL policy enforcement, and contract validation for mcp-calendar."""

from __future__ import annotations

from typing import Any

from mcp_calendar.backend import CalendarBackend, CalendarBackendError
from mcp_calendar.models import ExecutionContext, ToolError, parse_iso_datetime
from mcp_calendar.tokens import (
    SharedCalendarTokenLoader,
    TokenIsolationError,
    TokenLoadError,
    TokenScopeError,
)

SERVICE_NAME = "mcp-calendar"

TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "calendar.list_events",
        "scope": "shared",
        "hitl_required": False,
        "hitl_policy": "never",
        "description": "List events from the shared household Google Calendar.",
        "input_schema": {
            "type": "object",
            "required": ["start_iso", "end_iso"],
            "properties": {
                "start_iso": {"type": "string", "format": "date-time"},
                "end_iso": {"type": "string", "format": "date-time"},
                "query": {"type": "string"},
            },
        },
    },
    {
        "name": "calendar.create_event",
        "scope": "shared",
        "hitl_required": False,
        "hitl_policy": "email_triage",
        "description": (
            "Create an event in the shared household calendar "
            "(requires HITL approval when origin == 'email_triage')."
        ),
        "input_schema": {
            "type": "object",
            "required": ["summary", "start_iso", "end_iso"],
            "properties": {
                "summary": {"type": "string"},
                "start_iso": {"type": "string", "format": "date-time"},
                "end_iso": {"type": "string", "format": "date-time"},
                "location": {"type": "string"},
                "description": {"type": "string"},
            },
        },
    },
    {
        "name": "calendar.delete_event",
        "scope": "shared",
        "hitl_required": True,
        "hitl_policy": "always",
        "description": "Delete an event from the shared household calendar (ALWAYS requires HITL).",
        "input_schema": {
            "type": "object",
            "required": ["event_id", "reason"],
            "properties": {
                "event_id": {"type": "string"},
                "reason": {"type": "string"},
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


def _optional_str(arguments: dict[str, Any], field: str) -> str | None:
    if field not in arguments or arguments[field] is None:
        return None
    value = arguments[field]
    if not isinstance(value, str):
        raise ToolError(400, "INVALID_ARGS", f"Argument '{field}' must be a string")
    return value


def _validate_time_range(arguments: dict[str, Any]) -> tuple[str, str]:
    start_iso = _require_non_empty_str(arguments, "start_iso")
    end_iso = _require_non_empty_str(arguments, "end_iso")
    start_dt = parse_iso_datetime(start_iso, "start_iso")
    end_dt = parse_iso_datetime(end_iso, "end_iso")
    if end_dt <= start_dt:
        raise ToolError(
            400,
            "INVALID_ARGS",
            "Argument 'end_iso' must be strictly after 'start_iso'",
        )
    return start_iso, end_iso


class CalendarMCPService:
    """Enforces shared calendar HITL guardrails and dispatches Calendar tools."""

    def __init__(self, token_loader: SharedCalendarTokenLoader, backend: CalendarBackend) -> None:
        self._token_loader = token_loader
        self._backend = backend

    @staticmethod
    def list_tools() -> list[dict[str, Any]]:
        return [dict(tool) for tool in TOOL_DEFINITIONS]

    def _load_token(self):
        try:
            return self._token_loader.load()
        except (TokenIsolationError, TokenScopeError, TokenLoadError) as exc:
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

        try:
            if tool_name == "calendar.list_events":
                return self._handle_list_events(raw_arguments)
            if tool_name == "calendar.create_event":
                return self._handle_create_event(
                    context,
                    raw_arguments,
                    hitl_approved=hitl_approved,
                )
            if tool_name == "calendar.delete_event":
                return self._handle_delete_event(
                    raw_arguments,
                    hitl_approved=hitl_approved,
                )
        except CalendarBackendError as exc:
            raise ToolError(502, "UPSTREAM_ERROR", str(exc)) from exc

        raise ToolError(404, "NOT_FOUND", f"Unknown tool: {tool_name}")

    def _handle_list_events(self, arguments: dict[str, Any]) -> dict[str, Any]:
        start_iso, end_iso = _validate_time_range(arguments)
        query = _optional_str(arguments, "query")
        token = self._load_token()
        events = self._backend.list_events(
            token,
            start_iso=start_iso,
            end_iso=end_iso,
            query=query,
        )
        normalized: list[dict[str, Any]] = []
        for event in events:
            item: dict[str, Any] = {
                "id": str(event["id"]),
                "summary": str(event["summary"]),
                "start_iso": str(event["start_iso"]),
                "end_iso": str(event["end_iso"]),
            }
            if event.get("location") is not None:
                item["location"] = str(event["location"])
            if event.get("description") is not None:
                item["description"] = str(event["description"])
            normalized.append(item)
        return {"events": normalized}

    def _handle_create_event(
        self,
        context: ExecutionContext,
        arguments: dict[str, Any],
        *,
        hitl_approved: bool,
    ) -> dict[str, Any]:
        summary = _require_non_empty_str(arguments, "summary")
        start_iso, end_iso = _validate_time_range(arguments)
        location = _optional_str(arguments, "location")
        description = _optional_str(arguments, "description")

        # Hard HITL invariant: email_triage MUST NOT create calendar events without human approval.
        if context.origin == "email_triage" and not hitl_approved:
            raise ToolError(
                428,
                "HITL_REQUIRED",
                "calendar.create_event originated from email_triage and requires human approval",
            )

        token = self._load_token()
        result = self._backend.create_event(
            token,
            summary=summary,
            start_iso=start_iso,
            end_iso=end_iso,
            location=location,
            description=description,
        )
        return {
            "event_id": str(result["event_id"]),
            "html_link": str(result["html_link"]),
        }

    def _handle_delete_event(
        self,
        arguments: dict[str, Any],
        *,
        hitl_approved: bool,
    ) -> dict[str, Any]:
        event_id = _require_non_empty_str(arguments, "event_id")
        reason = _require_non_empty_str(arguments, "reason")

        # Hard HITL invariant: calendar.delete_event ALWAYS requires human approval.
        if not hitl_approved:
            raise ToolError(
                428,
                "HITL_REQUIRED",
                "calendar.delete_event always requires explicit human approval",
            )

        token = self._load_token()
        result = self._backend.delete_event(
            token,
            event_id=event_id,
            reason=reason,
        )
        return {
            "deleted": bool(result.get("deleted", True)),
            "event_id": str(result.get("event_id", event_id)),
        }

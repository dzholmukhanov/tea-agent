"""Shared request models and error types for mcp-gmail."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

VALID_CHAT_TYPES: frozenset[str] = frozenset({"private", "group", "scheduled"})
VALID_ORIGINS: frozenset[str] = frozenset({"user_message", "scheduled_job", "email_triage"})


class ToolError(Exception):
    """Structured MCP tool error mapped directly to HTTP status and JSON body."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
            },
        }


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Validated request context produced by the assistant Auth Router."""

    user_id: str
    telegram_user_id: int
    chat_type: str
    chat_id: int
    role: str
    origin: str

    @classmethod
    def from_dict(cls, raw: Any) -> ExecutionContext:
        if not isinstance(raw, dict):
            raise ToolError(400, "INVALID_ARGS", "Request field 'context' must be an object")

        user_id = raw.get("user_id")
        if not isinstance(user_id, str) or not user_id.strip():
            raise ToolError(400, "INVALID_ARGS", "context.user_id must be a non-empty string")

        telegram_user_id = raw.get("telegram_user_id")
        if isinstance(telegram_user_id, bool) or not isinstance(telegram_user_id, int):
            raise ToolError(400, "INVALID_ARGS", "context.telegram_user_id must be an integer")

        chat_type = raw.get("chat_type")
        if not isinstance(chat_type, str) or chat_type not in VALID_CHAT_TYPES:
            raise ToolError(
                400,
                "INVALID_ARGS",
                f"context.chat_type must be one of {sorted(VALID_CHAT_TYPES)}",
            )

        chat_id = raw.get("chat_id")
        if isinstance(chat_id, bool) or not isinstance(chat_id, int):
            raise ToolError(400, "INVALID_ARGS", "context.chat_id must be an integer")

        role = raw.get("role")
        if not isinstance(role, str) or not role.strip():
            raise ToolError(400, "INVALID_ARGS", "context.role must be a non-empty string")

        origin = raw.get("origin")
        if not isinstance(origin, str) or origin not in VALID_ORIGINS:
            raise ToolError(
                400,
                "INVALID_ARGS",
                f"context.origin must be one of {sorted(VALID_ORIGINS)}",
            )

        return cls(
            user_id=user_id,
            telegram_user_id=telegram_user_id,
            chat_type=chat_type,
            chat_id=chat_id,
            role=role,
            origin=origin,
        )

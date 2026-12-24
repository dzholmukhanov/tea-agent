"""Human-in-the-Loop (HITL) policy gate and SQLite pending-approval store."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .auth import ExecutionContext

ApprovalStatus = Literal["pending", "approved", "rejected", "expired"]
ApprovalAction = Literal["approve", "reject"]

CART_TOOL_PREFIXES: tuple[str, ...] = ("cart.", "cart-worker.", "cart_worker.")
EMAIL_TRIAGE_GATED_CALENDAR_TOOLS: frozenset[str] = frozenset(
    {
        "calendar.create_event",
        "calendar.update_event",
        "calendar.delete_event",
    }
)


class ApprovalError(RuntimeError):
    """Base error for HITL approval store operations."""


class ApprovalNotFoundError(ApprovalError):
    """Raised when an approval ID does not exist."""


class ApprovalExpiredError(ApprovalError):
    """Raised when attempting to decide an expired approval."""


class ApprovalStateError(ApprovalError):
    """Raised when attempting to decide an already-decided approval."""


class ApprovalAuthorizationError(PermissionError):
    """Raised when a user is not authorized to decide an approval."""


@dataclass(frozen=True)
class HITLDecision:
    """Result of evaluating HITL policy for a proposed tool invocation."""

    required: bool
    reason: str = ""
    summary: str = ""


@dataclass(frozen=True)
class PendingApproval:
    """Persisted pending/decided HITL approval record."""

    approval_id: str
    tool_name: str
    arguments: dict[str, Any]
    context: ExecutionContext
    reason: str
    summary: str
    status: ApprovalStatus
    created_at: float
    expires_at: float
    decided_at: float | None = None
    decided_by_telegram_user_id: int | None = None


def is_cart_tool(tool_name: str) -> bool:
    """Return True when ``tool_name`` targets the cart-worker sandbox."""
    lowered = tool_name.strip().lower()
    return lowered in {"cart-worker", "cart_worker"} or any(
        lowered.startswith(prefix) for prefix in CART_TOOL_PREFIXES
    )


def _format_action_summary(tool_name: str, arguments: dict[str, Any]) -> str:
    if tool_name == "calendar.delete_event":
        event_id = arguments.get("event_id", "<unknown>")
        reason = arguments.get("reason", "")
        return f"Delete calendar event '{event_id}' (reason: {reason})"
    if tool_name == "calendar.create_event":
        summary = arguments.get("summary", "<untitled>")
        start_iso = arguments.get("start_iso", "?")
        end_iso = arguments.get("end_iso", "?")
        return f"Create calendar event '{summary}' ({start_iso} -> {end_iso})"
    if is_cart_tool(tool_name):
        store = arguments.get("store", "<store>")
        items = arguments.get("items") or []
        item_count = len(items) if isinstance(items, list) else 0
        return f"Prepare shopping cart at '{store}' with {item_count} item(s)"
    return f"Execute '{tool_name}' with arguments {json.dumps(arguments, sort_keys=True)}"


def evaluate_hitl_policy(
    tool_name: str,
    arguments: dict[str, Any],
    context: ExecutionContext,
) -> HITLDecision:
    """Enforce docs/contracts/mcp-tools.md HITL confirmation rules.

    Rules:
    - ``calendar.delete_event`` ALWAYS requires explicit approval.
    - ``cart-worker`` (any cart tool) ALWAYS requires explicit approval.
    - ``calendar.create_event`` (and any mutating calendar tool) requires
      approval whenever ``context.origin == "email_triage"``.
    """
    normalized = tool_name.strip()
    summary = _format_action_summary(normalized, arguments)

    if normalized == "calendar.delete_event":
        return HITLDecision(
            required=True,
            reason="calendar.delete_event always requires human approval",
            summary=summary,
        )

    if is_cart_tool(normalized):
        return HITLDecision(
            required=True,
            reason="cart-worker always requires human approval before store automation",
            summary=summary,
        )

    if context.origin == "email_triage" and normalized in EMAIL_TRIAGE_GATED_CALENDAR_TOOLS:
        return HITLDecision(
            required=True,
            reason=f"{normalized} requires human approval when triggered by email_triage",
            summary=summary,
        )

    return HITLDecision(required=False, reason="", summary=summary)


def build_approval_keyboard(approval_id: str) -> list[list[dict[str, str]]]:
    """Build Telegram inline keyboard payload with [Approve] / [Reject] buttons."""
    return [
        [
            {"text": "Approve", "callback_data": f"hitl:approve:{approval_id}"},
            {"text": "Reject", "callback_data": f"hitl:reject:{approval_id}"},
        ]
    ]


def parse_approval_callback(callback_data: str) -> tuple[ApprovalAction, str] | None:
    """Parse ``hitl:<approve|reject>:<approval_id>`` callback data."""
    parts = callback_data.strip().split(":")
    if len(parts) != 3 or parts[0] != "hitl":
        return None
    action, approval_id = parts[1], parts[2]
    if action not in {"approve", "reject"} or not approval_id:
        return None
    return action, approval_id  # type: ignore[return-value]


class HITLStore:
    """SQLite-backed store for pending and decided HITL approval requests."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        default_ttl_seconds: int = 900,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if default_ttl_seconds <= 0:
            raise ValueError("default_ttl_seconds must be positive")
        self._db_path = str(db_path)
        self._default_ttl = default_ttl_seconds
        self._clock = clock or time.time

        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS hitl_approvals (
                    approval_id TEXT PRIMARY KEY,
                    tool_name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    context_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    decided_at REAL,
                    decided_by_telegram_user_id INTEGER
                )
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_hitl_status_expires
                ON hitl_approvals (status, expires_at)
                """
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> HITLStore:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _row_to_record(self, row: sqlite3.Row) -> PendingApproval:
        return PendingApproval(
            approval_id=str(row["approval_id"]),
            tool_name=str(row["tool_name"]),
            arguments=json.loads(row["arguments_json"]),
            context=ExecutionContext.from_dict(json.loads(row["context_json"])),
            reason=str(row["reason"]),
            summary=str(row["summary"]),
            status=row["status"],
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            decided_at=float(row["decided_at"]) if row["decided_at"] is not None else None,
            decided_by_telegram_user_id=(
                int(row["decided_by_telegram_user_id"])
                if row["decided_by_telegram_user_id"] is not None
                else None
            ),
        )

    def create_pending(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        context: ExecutionContext,
        *,
        reason: str,
        summary: str,
        ttl_seconds: int | None = None,
    ) -> PendingApproval:
        ttl = self._default_ttl if ttl_seconds is None else ttl_seconds
        if ttl <= 0:
            raise ValueError("ttl_seconds must be positive")
        now = float(self._clock())
        expires_at = now + ttl
        approval_id = secrets.token_urlsafe(12)

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO hitl_approvals (
                    approval_id, tool_name, arguments_json, context_json,
                    reason, summary, status, created_at, expires_at,
                    decided_at, decided_by_telegram_user_id
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL, NULL)
                """,
                (
                    approval_id,
                    tool_name,
                    json.dumps(arguments, sort_keys=True),
                    json.dumps(context.to_dict(), sort_keys=True),
                    reason,
                    summary,
                    now,
                    expires_at,
                ),
            )
        return PendingApproval(
            approval_id=approval_id,
            tool_name=tool_name,
            arguments=dict(arguments),
            context=context,
            reason=reason,
            summary=summary,
            status="pending",
            created_at=now,
            expires_at=expires_at,
        )

    def expire_stale(self) -> int:
        now = float(self._clock())
        with self._conn:
            cursor = self._conn.execute(
                """
                UPDATE hitl_approvals
                SET status = 'expired'
                WHERE status = 'pending' AND expires_at <= ?
                """,
                (now,),
            )
        return int(cursor.rowcount)

    def get(self, approval_id: str) -> PendingApproval | None:
        self.expire_stale()
        row = self._conn.execute(
            "SELECT * FROM hitl_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        if row is None:
            return None
        return self._row_to_record(row)

    def list_pending(self, *, chat_id: int | None = None) -> list[PendingApproval]:
        self.expire_stale()
        rows = self._conn.execute(
            "SELECT * FROM hitl_approvals WHERE status = 'pending' ORDER BY created_at ASC"
        ).fetchall()
        records = [self._row_to_record(row) for row in rows]
        if chat_id is not None:
            records = [r for r in records if r.context.chat_id == chat_id]
        return records

    def _decide(
        self,
        approval_id: str,
        target_status: Literal["approved", "rejected"],
        actor_telegram_user_id: int,
        allowed_approver_ids: set[int] | None = None,
        expected_chat_id: int | None = None,
    ) -> PendingApproval:
        self.expire_stale()
        row = self._conn.execute(
            "SELECT * FROM hitl_approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        if row is None:
            raise ApprovalNotFoundError(f"Approval '{approval_id}' not found")

        record = self._row_to_record(row)
        if record.status == "expired":
            raise ApprovalExpiredError(f"Approval '{approval_id}' has expired")
        if record.status != "pending":
            raise ApprovalStateError(f"Approval '{approval_id}' is already {record.status}")

        if expected_chat_id is not None and record.context.chat_id != expected_chat_id:
            raise ApprovalAuthorizationError(
                f"Chat {expected_chat_id} is not authorized to decide '{approval_id}'"
            )

        permitted_ids: set[int]
        if allowed_approver_ids is not None:
            permitted_ids = set(allowed_approver_ids)
        elif record.context.telegram_user_id != 0:
            permitted_ids = {record.context.telegram_user_id}
        else:
            permitted_ids = set()

        if actor_telegram_user_id not in permitted_ids:
            raise ApprovalAuthorizationError(
                f"User {actor_telegram_user_id} is not authorized to decide '{approval_id}'"
            )

        now = float(self._clock())
        with self._conn:
            cursor = self._conn.execute(
                """
                UPDATE hitl_approvals
                SET status = ?, decided_at = ?, decided_by_telegram_user_id = ?
                WHERE approval_id = ? AND status = 'pending'
                """,
                (target_status, now, actor_telegram_user_id, approval_id),
            )
        if cursor.rowcount != 1:
            raise ApprovalStateError(f"Approval '{approval_id}' was already decided concurrently")

        updated = self.get(approval_id)
        if updated is None:
            raise ApprovalNotFoundError(f"Approval '{approval_id}' disappeared after update")
        return updated

    def approve(
        self,
        approval_id: str,
        actor_telegram_user_id: int,
        *,
        allowed_approver_ids: set[int] | None = None,
        expected_chat_id: int | None = None,
    ) -> PendingApproval:
        return self._decide(
            approval_id,
            "approved",
            actor_telegram_user_id,
            allowed_approver_ids=allowed_approver_ids,
            expected_chat_id=expected_chat_id,
        )

    def reject(
        self,
        approval_id: str,
        actor_telegram_user_id: int,
        *,
        allowed_approver_ids: set[int] | None = None,
        expected_chat_id: int | None = None,
    ) -> PendingApproval:
        return self._decide(
            approval_id,
            "rejected",
            actor_telegram_user_id,
            allowed_approver_ids=allowed_approver_ids,
            expected_chat_id=expected_chat_id,
        )

"""Authorization router and tool-scope isolation for tea-agent.

Loads ``config/users.yaml`` (matching ``config/users.example.yaml``), validates
allowlisted private DMs and shared group chats, builds ``ExecutionContext``,
and enforces the hard invariant that ALL ``scope: personal`` tools are stripped
whenever ``chat_type != "private"``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

ChatType = Literal["private", "group", "scheduled"]
Origin = Literal["user_message", "scheduled_job", "email_triage"]
ToolScope = Literal["personal", "shared"]

VALID_SCOPES: frozenset[str] = frozenset({"personal", "shared"})
VALID_CHAT_TYPES: frozenset[str] = frozenset({"private", "group", "scheduled"})
VALID_ORIGINS: frozenset[str] = frozenset({"user_message", "scheduled_job", "email_triage"})


class AuthConfigError(ValueError):
    """Raised when users.yaml configuration is malformed or invalid."""


class AuthorizationError(PermissionError):
    """Raised when an unknown or unauthorized user/chat attempts access."""


@dataclass(frozen=True)
class UserRecord:
    """Allowlisted household user.

    Note: Personal OAuth token paths (such as ``gmail_token_path``) are
    intentionally omitted here because tokens live exclusively inside trusted
    MCP server containers and are never loaded by the assistant orchestrator.
    """

    id: str
    telegram_user_id: int
    role: str
    allowed_scopes: frozenset[str]


@dataclass(frozen=True)
class GroupRecord:
    """Allowlisted shared household group chat."""

    id: int
    name: str
    allowed_scopes: frozenset[str]


@dataclass(frozen=True)
class ToolDefinition:
    """Metadata describing an MCP or sandbox tool exposed to the orchestrator."""

    name: str
    scope: ToolScope
    description: str = ""
    server: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, server: str = "") -> ToolDefinition:
        name = str(data.get("name", "")).strip()
        scope = str(data.get("scope", "")).strip()
        if not name:
            raise ValueError("Tool definition missing non-empty 'name'")
        if scope not in VALID_SCOPES:
            raise ValueError(f"Tool '{name}' has invalid scope {scope!r}")
        raw_schema = data.get("input_schema") or data.get("parameters") or {}
        if not isinstance(raw_schema, dict):
            raw_schema = {}
        return cls(
            name=name,
            scope=scope,  # type: ignore[arg-type]
            description=str(data.get("description", "")),
            server=server or str(data.get("server", "")),
            input_schema=dict(raw_schema),
        )


@dataclass(frozen=True)
class ExecutionContext:
    """Validated request execution context matching docs/contracts/mcp-tools.md."""

    user_id: str
    telegram_user_id: int
    chat_type: ChatType
    chat_id: int
    role: str
    origin: Origin

    def __post_init__(self) -> None:
        if not self.user_id:
            raise ValueError("ExecutionContext.user_id must be non-empty")
        if self.chat_type not in VALID_CHAT_TYPES:
            raise ValueError(f"Invalid chat_type: {self.chat_type!r}")
        if self.origin not in VALID_ORIGINS:
            raise ValueError(f"Invalid origin: {self.origin!r}")

    def with_origin(self, origin: Origin) -> ExecutionContext:
        """Return a copy of this context with an updated origin."""
        return ExecutionContext(
            user_id=self.user_id,
            telegram_user_id=self.telegram_user_id,
            chat_type=self.chat_type,
            chat_id=self.chat_id,
            role=self.role,
            origin=origin,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the exact JSON contract expected by MCP servers."""
        return {
            "user_id": self.user_id,
            "telegram_user_id": self.telegram_user_id,
            "chat_type": self.chat_type,
            "chat_id": self.chat_id,
            "role": self.role,
            "origin": self.origin,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExecutionContext:
        return cls(
            user_id=str(data["user_id"]),
            telegram_user_id=int(data["telegram_user_id"]),
            chat_type=data["chat_type"],
            chat_id=int(data["chat_id"]),
            role=str(data["role"]),
            origin=data["origin"],
        )


def _require_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AuthConfigError(f"Field '{field_name}' must be an integer, got {value!r}")
    return value


def _parse_scopes(raw: Any, owner_label: str) -> frozenset[str]:
    if not isinstance(raw, list) or not raw:
        raise AuthConfigError(f"{owner_label} must define a non-empty 'allowed_scopes' list")
    scopes: set[str] = set()
    for item in raw:
        scope = str(item).strip()
        if scope not in VALID_SCOPES:
            raise AuthConfigError(f"{owner_label} contains unsupported scope {scope!r}")
        scopes.add(scope)
    return frozenset(scopes)


class AuthRouter:
    """Allowlist validator and per-context tool scope filter."""

    def __init__(
        self,
        users: Sequence[UserRecord],
        groups: Sequence[GroupRecord],
    ) -> None:
        self._users_by_tg_id: dict[int, UserRecord] = {}
        self._users_by_id: dict[str, UserRecord] = {}
        for user in users:
            if user.telegram_user_id in self._users_by_tg_id:
                raise AuthConfigError(f"Duplicate telegram_user_id: {user.telegram_user_id}")
            if user.id in self._users_by_id:
                raise AuthConfigError(f"Duplicate user id: {user.id!r}")
            self._users_by_tg_id[user.telegram_user_id] = user
            self._users_by_id[user.id] = user

        self._groups_by_id: dict[int, GroupRecord] = {}
        for group in groups:
            if group.id in self._groups_by_id:
                raise AuthConfigError(f"Duplicate group id: {group.id}")
            # Hard invariant: group chats may NEVER hold personal scope.
            safe_scopes = frozenset(s for s in group.allowed_scopes if s != "personal")
            self._groups_by_id[group.id] = GroupRecord(
                id=group.id,
                name=group.name,
                allowed_scopes=safe_scopes,
            )

    @classmethod
    def from_yaml_file(cls, path: str | Path) -> AuthRouter:
        config_path = Path(path)
        if not config_path.is_file():
            raise AuthConfigError(f"Users config file not found: {config_path}")
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise AuthConfigError("Users config must be a YAML mapping")
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuthRouter:
        version = data.get("version")
        if version != 1:
            raise AuthConfigError(f"Unsupported users config version: {version!r} (expected 1)")

        raw_users = data.get("users")
        if not isinstance(raw_users, list):
            raise AuthConfigError("'users' must be a list")

        raw_groups = data.get("groups") or []
        if not isinstance(raw_groups, list):
            raise AuthConfigError("'groups' must be a list")

        users: list[UserRecord] = []
        for idx, entry in enumerate(raw_users):
            if not isinstance(entry, dict):
                raise AuthConfigError(f"users[{idx}] must be a mapping")
            user_id = str(entry.get("id", "")).strip()
            if not user_id:
                raise AuthConfigError(f"users[{idx}] missing non-empty 'id'")
            tg_id = _require_int(entry.get("telegram_user_id"), f"users[{idx}].telegram_user_id")
            role = str(entry.get("role", "member")).strip() or "member"
            scopes = _parse_scopes(entry.get("allowed_scopes"), f"user '{user_id}'")
            users.append(
                UserRecord(
                    id=user_id,
                    telegram_user_id=tg_id,
                    role=role,
                    allowed_scopes=scopes,
                )
            )

        groups: list[GroupRecord] = []
        for idx, entry in enumerate(raw_groups):
            if not isinstance(entry, dict):
                raise AuthConfigError(f"groups[{idx}] must be a mapping")
            group_id = _require_int(entry.get("id"), f"groups[{idx}].id")
            name = str(entry.get("name", "")).strip() or f"group-{group_id}"
            scopes = _parse_scopes(entry.get("allowed_scopes"), f"group '{name}'")
            if "personal" in scopes:
                raise AuthConfigError(
                    f"Group '{name}' ({group_id}) MUST NOT declare 'personal' in allowed_scopes"
                )
            groups.append(GroupRecord(id=group_id, name=name, allowed_scopes=scopes))

        return cls(users=users, groups=groups)

    @property
    def users(self) -> tuple[UserRecord, ...]:
        return tuple(self._users_by_id.values())

    @property
    def groups(self) -> tuple[GroupRecord, ...]:
        return tuple(self._groups_by_id.values())

    def admin_telegram_ids(self) -> set[int]:
        return {u.telegram_user_id for u in self._users_by_id.values() if u.role == "admin"}

    def get_user_by_telegram_id(self, telegram_user_id: int) -> UserRecord | None:
        return self._users_by_tg_id.get(telegram_user_id)

    def get_group(self, chat_id: int) -> GroupRecord | None:
        return self._groups_by_id.get(chat_id)

    def authorize_private_dm(
        self,
        telegram_user_id: int,
        chat_id: int | None = None,
        *,
        origin: Origin = "user_message",
    ) -> ExecutionContext:
        user = self._users_by_tg_id.get(telegram_user_id)
        if user is None:
            raise AuthorizationError(f"Unknown telegram user id: {telegram_user_id}")
        resolved_chat_id = telegram_user_id if chat_id is None else chat_id
        if resolved_chat_id != telegram_user_id:
            raise AuthorizationError(
                f"Private DM chat_id ({resolved_chat_id}) does not match "
                f"telegram_user_id ({telegram_user_id})"
            )
        return ExecutionContext(
            user_id=user.id,
            telegram_user_id=user.telegram_user_id,
            chat_type="private",
            chat_id=resolved_chat_id,
            role=user.role,
            origin=origin,
        )

    def authorize_group_message(
        self,
        telegram_user_id: int,
        chat_id: int,
        *,
        origin: Origin = "user_message",
    ) -> ExecutionContext:
        group = self._groups_by_id.get(chat_id)
        if group is None:
            raise AuthorizationError(f"Group chat {chat_id} is not allowlisted")
        user = self._users_by_tg_id.get(telegram_user_id)
        if user is None:
            raise AuthorizationError(
                f"Unknown telegram user id {telegram_user_id} in group {chat_id}"
            )
        return ExecutionContext(
            user_id=user.id,
            telegram_user_id=user.telegram_user_id,
            chat_type="group",
            chat_id=group.id,
            role=user.role,
            origin=origin,
        )

    def authorize_message(
        self,
        telegram_user_id: int,
        chat_id: int,
        chat_type: str,
        *,
        origin: Origin = "user_message",
    ) -> ExecutionContext:
        normalized = "group" if chat_type == "supergroup" else chat_type
        if normalized == "private":
            return self.authorize_private_dm(telegram_user_id, chat_id, origin=origin)
        if normalized == "group":
            return self.authorize_group_message(telegram_user_id, chat_id, origin=origin)
        raise AuthorizationError(f"Unsupported chat type for incoming message: {chat_type!r}")

    def build_scheduled_context(
        self,
        target_chat_id: int,
        job_id: str,
    ) -> ExecutionContext:
        if target_chat_id not in self._groups_by_id and target_chat_id not in self._users_by_tg_id:
            raise AuthorizationError(
                f"Scheduled job target chat {target_chat_id} is not allowlisted"
            )
        return ExecutionContext(
            user_id=f"scheduler:{job_id}",
            telegram_user_id=0,
            chat_type="scheduled",
            chat_id=target_chat_id,
            role="scheduler",
            origin="scheduled_job",
        )

    def allowed_scopes_for(self, context: ExecutionContext) -> frozenset[str]:
        """Return effective tool scopes for the given execution context.

        Hard invariant: whenever ``context.chat_type != "private"``,
        ``personal`` scope is ALWAYS excluded.
        """
        if context.chat_type != "private":
            if context.chat_type == "group":
                group = self._groups_by_id.get(context.chat_id)
                if group is None:
                    return frozenset()
                return frozenset(s for s in group.allowed_scopes if s == "shared")
            if context.chat_type == "scheduled":
                if context.chat_id in self._groups_by_id or context.chat_id in self._users_by_tg_id:
                    return frozenset({"shared"})
                return frozenset()
            return frozenset()

        user = self._users_by_tg_id.get(context.telegram_user_id)
        if user is None or user.id != context.user_id:
            return frozenset()
        return user.allowed_scopes

    def is_tool_allowed(self, context: ExecutionContext, tool: ToolDefinition) -> bool:
        """Check whether a tool is permitted in the given context."""
        if context.chat_type != "private" and tool.scope != "shared":
            return False
        return tool.scope in self.allowed_scopes_for(context)

    def filter_tools(
        self,
        context: ExecutionContext,
        tools: Sequence[ToolDefinition],
    ) -> list[ToolDefinition]:
        """Filter tools according to context authorization and scope isolation.

        Whenever ``context.chat_type != "private"``, ALL ``scope: personal``
        tools are stripped unconditionally.
        """
        allowed_scopes = self.allowed_scopes_for(context)
        result: list[ToolDefinition] = []
        for tool in tools:
            if context.chat_type != "private" and tool.scope != "shared":
                continue
            if tool.scope in allowed_scopes:
                result.append(tool)
        return result

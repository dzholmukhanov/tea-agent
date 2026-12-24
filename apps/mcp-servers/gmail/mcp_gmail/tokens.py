"""Per-user isolated OAuth token loader for mcp-gmail.

Enforces strict user_id validation, path-traversal protection, symlink rejection,
cross-user verification, and an explicit OAuth scope allowlist (drafts only).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Hard invariant (AGENTS.md): Gmail OAuth scopes are strictly limited to
# readonly, modify, and compose (drafts only).
ALLOWED_GMAIL_SCOPES: frozenset[str] = frozenset(
    {
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/gmail.compose",
    }
)

USER_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
GOOGLE_OAUTH_ENDPOINT = "https://oauth2.googleapis.com/token"


class TokenLoadError(Exception):
    """Base error for OAuth token loading failures."""


class TokenIsolationError(TokenLoadError):
    """Raised when a user_id or token path violates per-user isolation."""


class TokenScopeError(TokenLoadError):
    """Raised when a token requests or carries any scope outside the allowlist."""


@dataclass(frozen=True, slots=True)
class UserOAuthToken:
    """In-memory representation of a single user's Gmail OAuth credentials."""

    user_id: str
    access_token: str | None
    refresh_token: str | None
    token_uri: str
    client_id: str | None
    client_secret: str | None
    scopes: tuple[str, ...]
    expiry: str | None = None

    def __repr__(self) -> str:
        return (
            f"UserOAuthToken(user_id={self.user_id!r}, "
            f"scopes={self.scopes!r}, "
            f"has_access_token={bool(self.access_token)}, "
            f"has_refresh_token={bool(self.refresh_token)})"
        )


def validate_user_id(user_id: str) -> str:
    """Validate that user_id is a safe single-segment identifier."""
    if not isinstance(user_id, str) or not USER_ID_PATTERN.fullmatch(user_id):
        raise TokenIsolationError(
            "Invalid user_id: must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ with no path separators"
        )
    return user_id


def validate_scopes(scopes: Iterable[str]) -> tuple[str, ...]:
    """Ensure every OAuth scope is explicitly permitted by ALLOWED_GMAIL_SCOPES."""
    cleaned: list[str] = []
    for scope in scopes:
        if not isinstance(scope, str) or not scope.strip():
            raise TokenScopeError("OAuth scopes must be non-empty strings")
        value = scope.strip()
        if value not in ALLOWED_GMAIL_SCOPES:
            raise TokenScopeError(f"Disallowed OAuth scope: {value!r}")
        if value not in cleaned:
            cleaned.append(value)

    if not cleaned:
        raise TokenScopeError("OAuth token must declare at least one allowed Gmail scope")
    return tuple(cleaned)


def _extract_raw_scopes(data: dict[str, Any]) -> list[str]:
    if "scopes" in data:
        raw_scopes = data["scopes"]
        if not isinstance(raw_scopes, list):
            raise TokenScopeError("Token field 'scopes' must be a list of strings")
        return raw_scopes
    if "scope" in data:
        raw_scope = data["scope"]
        if not isinstance(raw_scope, str):
            raise TokenScopeError("Token field 'scope' must be a space-delimited string")
        return [part for part in raw_scope.split() if part]
    raise TokenScopeError("Token file must explicitly specify allowed OAuth scopes")


class PerUserTokenLoader:
    """Loads per-user Gmail OAuth tokens strictly confined to TOKENS_DIR."""

    def __init__(self, tokens_dir: str | Path) -> None:
        self._tokens_dir = Path(tokens_dir).resolve(strict=False)

    @property
    def tokens_dir(self) -> Path:
        return self._tokens_dir

    def resolve_token_path(self, user_id: str) -> Path:
        """Resolve `<tokens_dir>/<user_id>_gmail.json` without allowing traversal or symlinks."""
        safe_user_id = validate_user_id(user_id)
        expected_name = f"{safe_user_id}_gmail.json"
        candidate = self._tokens_dir / expected_name

        if candidate.is_symlink():
            raise TokenIsolationError(
                f"Symlink token paths are forbidden for user {safe_user_id!r}"
            )

        resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(self._tokens_dir):
            raise TokenIsolationError("Resolved token path escapes configured token directory")
        if resolved.parent != self._tokens_dir or resolved.name != expected_name:
            raise TokenIsolationError("Resolved token path does not match isolated user filename")

        return resolved

    def load(self, user_id: str) -> UserOAuthToken:
        """Load and validate the isolated OAuth token for `user_id`."""
        safe_user_id = validate_user_id(user_id)
        token_path = self.resolve_token_path(safe_user_id)

        if not token_path.exists():
            raise TokenLoadError(f"OAuth token not found for user {safe_user_id!r}")
        if not token_path.is_file():
            raise TokenIsolationError(f"Token path for user {safe_user_id!r} is not a regular file")

        try:
            raw_text = token_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            raise TokenLoadError(f"Failed to parse token file for user {safe_user_id!r}") from exc

        if not isinstance(data, dict):
            raise TokenLoadError(f"Token file for user {safe_user_id!r} must be a JSON object")

        embedded_user = data.get("user_id")
        if embedded_user is not None and embedded_user != safe_user_id:
            raise TokenIsolationError(
                f"Token file owner mismatch: expected {safe_user_id!r}, got {embedded_user!r}"
            )

        scopes = validate_scopes(_extract_raw_scopes(data))

        access_token = data.get("token") or data.get("access_token")
        refresh_token = data.get("refresh_token")
        if not access_token and not refresh_token:
            raise TokenLoadError(
                f"Token file for user {safe_user_id!r} missing access/refresh credentials"
            )

        token_uri = data.get("token_uri") or GOOGLE_OAUTH_ENDPOINT
        if not isinstance(token_uri, str) or not token_uri.startswith("https://"):
            raise TokenLoadError("Token field 'token_uri' must be an https URL")

        return UserOAuthToken(
            user_id=safe_user_id,
            access_token=str(access_token) if access_token else None,
            refresh_token=str(refresh_token) if refresh_token else None,
            token_uri=token_uri,
            client_id=str(data["client_id"]) if data.get("client_id") else None,
            client_secret=str(data["client_secret"]) if data.get("client_secret") else None,
            scopes=scopes,
            expiry=str(data["expiry"]) if data.get("expiry") else None,
        )

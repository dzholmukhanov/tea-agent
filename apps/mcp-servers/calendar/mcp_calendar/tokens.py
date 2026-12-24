"""Shared household Google Calendar OAuth token loader."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ALLOWED_CALENDAR_SCOPES: frozenset[str] = frozenset(
    {
        "https://www.googleapis.com/auth/calendar",
        "https://www.googleapis.com/auth/calendar.events",
        "https://www.googleapis.com/auth/calendar.readonly",
    }
)

DEFAULT_CALENDAR_ID = "primary"
GOOGLE_OAUTH_ENDPOINT = "https://oauth2.googleapis.com/token"


class TokenLoadError(Exception):
    """Base error for shared calendar OAuth token loading."""


class TokenIsolationError(TokenLoadError):
    """Raised when the configured calendar token path escapes its allowed root or uses symlinks."""


class TokenScopeError(TokenLoadError):
    """Raised when the calendar token carries scopes outside ALLOWED_CALENDAR_SCOPES."""


@dataclass(frozen=True, slots=True)
class CalendarOAuthToken:
    """In-memory representation of the shared household Google Calendar OAuth credentials."""

    calendar_id: str
    access_token: str | None
    refresh_token: str | None
    token_uri: str
    client_id: str | None
    client_secret: str | None
    scopes: tuple[str, ...]
    expiry: str | None = None

    def __repr__(self) -> str:
        return (
            f"CalendarOAuthToken(calendar_id={self.calendar_id!r}, "
            f"scopes={self.scopes!r}, "
            f"has_access_token={bool(self.access_token)}, "
            f"has_refresh_token={bool(self.refresh_token)})"
        )


def validate_calendar_scopes(scopes: Iterable[str]) -> tuple[str, ...]:
    """Ensure every OAuth scope is explicitly permitted by ALLOWED_CALENDAR_SCOPES."""
    cleaned: list[str] = []
    for scope in scopes:
        if not isinstance(scope, str) or not scope.strip():
            raise TokenScopeError("OAuth scopes must be non-empty strings")
        value = scope.strip()
        if value not in ALLOWED_CALENDAR_SCOPES:
            raise TokenScopeError(f"Disallowed Calendar OAuth scope: {value!r}")
        if value not in cleaned:
            cleaned.append(value)

    if not cleaned:
        raise TokenScopeError("Calendar OAuth token must declare at least one allowed scope")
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
    raise TokenScopeError("Token file must explicitly specify allowed Calendar OAuth scopes")


class SharedCalendarTokenLoader:
    """Loads the shared household Google Calendar OAuth token safely."""

    def __init__(
        self,
        token_path: str | Path,
        *,
        calendar_id: str = DEFAULT_CALENDAR_ID,
        allowed_dir: str | Path | None = None,
    ) -> None:
        if not isinstance(calendar_id, str) or not calendar_id.strip():
            raise ValueError("calendar_id must be a non-empty string")
        self._raw_token_path = Path(token_path)
        self._calendar_id = calendar_id.strip()
        self._allowed_dir = Path(allowed_dir).resolve(strict=False) if allowed_dir else None

    @property
    def calendar_id(self) -> str:
        return self._calendar_id

    @property
    def token_path(self) -> Path:
        return self._raw_token_path

    def resolve_token_path(self) -> Path:
        candidate = self._raw_token_path
        if candidate.is_symlink():
            raise TokenIsolationError("Symlink calendar token paths are forbidden")

        resolved = candidate.resolve(strict=False)
        if self._allowed_dir is not None and not resolved.is_relative_to(self._allowed_dir):
            raise TokenIsolationError(
                "Configured calendar token path escapes allowed token directory"
            )
        return resolved

    def load(self) -> CalendarOAuthToken:
        resolved = self.resolve_token_path()
        if not resolved.exists():
            raise TokenLoadError(f"Shared calendar OAuth token not found at {resolved.name!r}")
        if not resolved.is_file():
            raise TokenIsolationError("Shared calendar token path is not a regular file")

        try:
            data = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TokenLoadError("Failed to parse shared calendar OAuth token file") from exc

        if not isinstance(data, dict):
            raise TokenLoadError("Shared calendar OAuth token file must be a JSON object")

        scopes = validate_calendar_scopes(_extract_raw_scopes(data))

        access_token = data.get("token") or data.get("access_token")
        refresh_token = data.get("refresh_token")
        if not access_token and not refresh_token:
            raise TokenLoadError("Shared calendar OAuth token missing access/refresh credentials")

        token_uri = data.get("token_uri") or GOOGLE_OAUTH_ENDPOINT
        if not isinstance(token_uri, str) or not token_uri.startswith("https://"):
            raise TokenLoadError("Token field 'token_uri' must be an https URL")

        return CalendarOAuthToken(
            calendar_id=self._calendar_id,
            access_token=str(access_token) if access_token else None,
            refresh_token=str(refresh_token) if refresh_token else None,
            token_uri=token_uri,
            client_id=str(data["client_id"]) if data.get("client_id") else None,
            client_secret=str(data["client_secret"]) if data.get("client_secret") else None,
            scopes=scopes,
            expiry=str(data["expiry"]) if data.get("expiry") else None,
        )

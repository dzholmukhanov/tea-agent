"""Pluggable Google Calendar API backend."""

from __future__ import annotations

from typing import Any, Protocol

from mcp_calendar.tokens import CalendarOAuthToken, validate_calendar_scopes


class CalendarBackendError(Exception):
    """Raised when the upstream Google Calendar API returns an error."""


class CalendarBackend(Protocol):
    """Protocol implemented by Google Calendar API backends (and test doubles)."""

    def list_events(
        self,
        token: CalendarOAuthToken,
        *,
        start_iso: str,
        end_iso: str,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        """List calendar events within [start_iso, end_iso]."""
        ...

    def create_event(
        self,
        token: CalendarOAuthToken,
        *,
        summary: str,
        start_iso: str,
        end_iso: str,
        location: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Create a calendar event and return {event_id, html_link}."""
        ...

    def delete_event(
        self,
        token: CalendarOAuthToken,
        *,
        event_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """Delete a calendar event and return {deleted: True, event_id}."""
        ...


def parse_calendar_event(raw_event: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Google Calendar API event resource into the contract output shape."""
    start_obj = raw_event.get("start") or {}
    end_obj = raw_event.get("end") or {}
    start_iso = str(start_obj.get("dateTime") or start_obj.get("date") or "")
    end_iso = str(end_obj.get("dateTime") or end_obj.get("date") or "")

    event: dict[str, Any] = {
        "id": str(raw_event.get("id", "")),
        "summary": str(raw_event.get("summary", "")),
        "start_iso": start_iso,
        "end_iso": end_iso,
    }
    if raw_event.get("location") is not None:
        event["location"] = str(raw_event["location"])
    if raw_event.get("description") is not None:
        event["description"] = str(raw_event["description"])
    return event


def build_event_body(
    *,
    summary: str,
    start_iso: str,
    end_iso: str,
    location: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Construct the Google Calendar API events.insert request body."""
    body: dict[str, Any] = {
        "summary": summary,
        "start": {"dateTime": start_iso},
        "end": {"dateTime": end_iso},
    }
    if location is not None:
        body["location"] = location
    if description is not None:
        body["description"] = description
    return body


class GoogleApiCalendarBackend:
    """Production Google Calendar API backend using official google-api-python-client."""

    def _build_client(self, token: CalendarOAuthToken) -> Any:
        scopes = list(validate_calendar_scopes(token.scopes))
        try:
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build
        except ImportError as exc:
            raise CalendarBackendError(
                "google-api-python-client and google-auth must be installed for live Calendar calls"
            ) from exc

        creds = Credentials(
            token=token.access_token,
            refresh_token=token.refresh_token,
            token_uri=token.token_uri,
            client_id=token.client_id,
            client_secret=token.client_secret,
            scopes=scopes,
        )
        return build("calendar", "v3", credentials=creds, cache_discovery=False)

    def list_events(
        self,
        token: CalendarOAuthToken,
        *,
        start_iso: str,
        end_iso: str,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        try:
            client = self._build_client(token)
            params: dict[str, Any] = {
                "calendarId": token.calendar_id,
                "timeMin": start_iso,
                "timeMax": end_iso,
                "singleEvents": True,
                "orderBy": "startTime",
            }
            if query:
                params["q"] = query
            resp = client.events().list(**params).execute()
            return [parse_calendar_event(item) for item in (resp.get("items") or [])]
        except CalendarBackendError:
            raise
        except Exception as exc:
            raise CalendarBackendError(f"Calendar list_events failed: {exc}") from exc

    def create_event(
        self,
        token: CalendarOAuthToken,
        *,
        summary: str,
        start_iso: str,
        end_iso: str,
        location: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        try:
            client = self._build_client(token)
            body = build_event_body(
                summary=summary,
                start_iso=start_iso,
                end_iso=end_iso,
                location=location,
                description=description,
            )
            created = client.events().insert(calendarId=token.calendar_id, body=body).execute()
            return {
                "event_id": str(created.get("id", "")),
                "html_link": str(created.get("htmlLink", "")),
            }
        except CalendarBackendError:
            raise
        except Exception as exc:
            raise CalendarBackendError(f"Calendar create_event failed: {exc}") from exc

    def delete_event(
        self,
        token: CalendarOAuthToken,
        *,
        event_id: str,
        reason: str,
    ) -> dict[str, Any]:
        _ = reason  # Audited by caller/service; Google Calendar delete API takes eventId only.
        try:
            client = self._build_client(token)
            client.events().delete(calendarId=token.calendar_id, eventId=event_id).execute()
            return {
                "deleted": True,
                "event_id": event_id,
            }
        except CalendarBackendError:
            raise
        except Exception as exc:
            raise CalendarBackendError(f"Calendar delete_event failed: {exc}") from exc

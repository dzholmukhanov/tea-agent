"""Pluggable Gmail API backend (strictly read, label-modify, and drafts only)."""

from __future__ import annotations

import base64
from email.message import EmailMessage
from typing import Any, Protocol

from mcp_gmail.tokens import UserOAuthToken, validate_scopes


class GmailBackendError(Exception):
    """Raised when the upstream Gmail API returns an error."""


class GmailBackend(Protocol):
    """Protocol implemented by Gmail API backends (and test doubles)."""

    def list_messages(
        self,
        token: UserOAuthToken,
        *,
        query: str | None = None,
        max_results: int = 10,
        label_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List message summaries matching optional query/label filters."""
        ...

    def get_message(
        self,
        token: UserOAuthToken,
        *,
        message_id: str,
    ) -> dict[str, Any]:
        """Fetch a single message including decoded plain-text body."""
        ...

    def manage_labels(
        self,
        token: UserOAuthToken,
        *,
        message_id: str,
        add_labels: list[str] | None = None,
        remove_labels: list[str] | None = None,
    ) -> dict[str, Any]:
        """Add or remove labels on a single message."""
        ...

    def create_draft(
        self,
        token: UserOAuthToken,
        *,
        to: str,
        subject: str,
        body: str,
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a Gmail draft (drafts only; never sends)."""
        ...


def extract_headers(payload: dict[str, Any]) -> dict[str, str]:
    """Extract lowercase header map from a Gmail message payload."""
    headers: dict[str, str] = {}
    for entry in payload.get("headers") or []:
        if isinstance(entry, dict):
            name = entry.get("name")
            value = entry.get("value")
            if isinstance(name, str) and isinstance(value, str):
                headers[name.lower()] = value
    return headers


def decode_body_data(encoded: str) -> str:
    """Decode Gmail base64url-encoded payload body data into UTF-8 text."""
    padding = "=" * (-len(encoded) % 4)
    raw = base64.urlsafe_b64decode(encoded + padding)
    return raw.decode("utf-8", errors="replace")


def extract_body_text(payload: dict[str, Any]) -> str:
    """Extract plain-text body from a Gmail API message payload tree."""
    mime_type = str(payload.get("mimeType", "")).lower()
    body_data = (payload.get("body") or {}).get("data")
    if mime_type == "text/plain" and isinstance(body_data, str) and body_data:
        return decode_body_data(body_data)

    parts = payload.get("parts") or []
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict) and str(part.get("mimeType", "")).lower() == "text/plain":
                part_data = (part.get("body") or {}).get("data")
                if isinstance(part_data, str) and part_data:
                    return decode_body_data(part_data)
        for part in parts:
            if isinstance(part, dict):
                nested = extract_body_text(part)
                if nested:
                    return nested

    if isinstance(body_data, str) and body_data:
        return decode_body_data(body_data)
    return ""


def build_raw_draft_message(
    *,
    to: str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
) -> str:
    """Build a base64url-encoded RFC 2822 message suitable for Gmail drafts.create."""
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


def parse_message_summary(raw_msg: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Gmail API message object into the contract summary shape."""
    payload = raw_msg.get("payload") or {}
    headers = extract_headers(payload)
    return {
        "id": str(raw_msg.get("id", "")),
        "thread_id": str(raw_msg.get("threadId", "")),
        "subject": headers.get("subject", ""),
        "sender": headers.get("from", ""),
        "date": headers.get("date", ""),
        "snippet": str(raw_msg.get("snippet", "")),
        "labels": [str(lbl) for lbl in (raw_msg.get("labelIds") or [])],
    }


def parse_message_detail(raw_msg: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Gmail API full message object into the contract detail shape."""
    payload = raw_msg.get("payload") or {}
    headers = extract_headers(payload)
    body_text = extract_body_text(payload) or str(raw_msg.get("snippet", ""))
    return {
        "id": str(raw_msg.get("id", "")),
        "thread_id": str(raw_msg.get("threadId", "")),
        "subject": headers.get("subject", ""),
        "sender": headers.get("from", ""),
        "date": headers.get("date", ""),
        "body_text": body_text,
        "untrusted": True,
    }


class GoogleApiGmailBackend:
    """Production Gmail API backend using official google-api-python-client.

    Strictly implements read, label-modify, and draft creation endpoints.
    """

    def _build_client(self, token: UserOAuthToken) -> Any:
        scopes = list(validate_scopes(token.scopes))
        try:
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build
        except ImportError as exc:
            raise GmailBackendError(
                "google-api-python-client and google-auth must be installed for live Gmail calls"
            ) from exc

        creds = Credentials(
            token=token.access_token,
            refresh_token=token.refresh_token,
            token_uri=token.token_uri,
            client_id=token.client_id,
            client_secret=token.client_secret,
            scopes=scopes,
        )
        return build("gmail", "v1", credentials=creds, cache_discovery=False)

    def list_messages(
        self,
        token: UserOAuthToken,
        *,
        query: str | None = None,
        max_results: int = 10,
        label_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        try:
            client = self._build_client(token)
            params: dict[str, Any] = {"userId": "me", "maxResults": max_results}
            if query:
                params["q"] = query
            if label_ids:
                params["labelIds"] = label_ids

            listing = client.users().messages().list(**params).execute()
            items = listing.get("messages") or []
            results: list[dict[str, Any]] = []
            for item in items:
                msg_id = item.get("id")
                if not msg_id:
                    continue
                meta = (
                    client.users()
                    .messages()
                    .get(
                        userId="me",
                        id=msg_id,
                        format="metadata",
                        metadataHeaders=["Subject", "From", "Date"],
                    )
                    .execute()
                )
                results.append(parse_message_summary(meta))
            return results
        except GmailBackendError:
            raise
        except Exception as exc:
            raise GmailBackendError(f"Gmail list_messages failed: {exc}") from exc

    def get_message(
        self,
        token: UserOAuthToken,
        *,
        message_id: str,
    ) -> dict[str, Any]:
        try:
            client = self._build_client(token)
            raw_msg = (
                client.users().messages().get(userId="me", id=message_id, format="full").execute()
            )
            return parse_message_detail(raw_msg)
        except GmailBackendError:
            raise
        except Exception as exc:
            raise GmailBackendError(f"Gmail get_message failed: {exc}") from exc

    def manage_labels(
        self,
        token: UserOAuthToken,
        *,
        message_id: str,
        add_labels: list[str] | None = None,
        remove_labels: list[str] | None = None,
    ) -> dict[str, Any]:
        try:
            client = self._build_client(token)
            body: dict[str, Any] = {
                "addLabelIds": add_labels or [],
                "removeLabelIds": remove_labels or [],
            }
            updated = (
                client.users().messages().modify(userId="me", id=message_id, body=body).execute()
            )
            return {
                "message_id": str(updated.get("id", message_id)),
                "labels": [str(lbl) for lbl in (updated.get("labelIds") or [])],
            }
        except GmailBackendError:
            raise
        except Exception as exc:
            raise GmailBackendError(f"Gmail manage_labels failed: {exc}") from exc

    def create_draft(
        self,
        token: UserOAuthToken,
        *,
        to: str,
        subject: str,
        body: str,
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            client = self._build_client(token)
            thread_id: str | None = None
            in_reply_to: str | None = None

            if reply_to_message_id:
                orig = (
                    client.users()
                    .messages()
                    .get(
                        userId="me",
                        id=reply_to_message_id,
                        format="metadata",
                        metadataHeaders=["Message-ID"],
                    )
                    .execute()
                )
                thread_id = orig.get("threadId")
                orig_headers = extract_headers(orig.get("payload") or {})
                in_reply_to = orig_headers.get("message-id") or reply_to_message_id

            raw_mime = build_raw_draft_message(
                to=to,
                subject=subject,
                body=body,
                in_reply_to=in_reply_to,
            )
            message_body: dict[str, Any] = {"raw": raw_mime}
            if thread_id:
                message_body["threadId"] = thread_id

            created = (
                client.users()
                .drafts()
                .create(userId="me", body={"message": message_body})
                .execute()
            )
            draft_msg = created.get("message") or {}
            return {
                "draft_id": str(created.get("id", "")),
                "message_id": str(draft_msg.get("id", "")),
            }
        except GmailBackendError:
            raise
        except Exception as exc:
            raise GmailBackendError(f"Gmail create_draft failed: {exc}") from exc

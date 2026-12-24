"""Per-user isolated Gmail MCP server (drafts only)."""

from mcp_gmail.backend import GmailBackend, GoogleApiGmailBackend
from mcp_gmail.models import ExecutionContext, ToolError
from mcp_gmail.server import create_server
from mcp_gmail.service import GmailMCPService
from mcp_gmail.tokens import (
    ALLOWED_GMAIL_SCOPES,
    PerUserTokenLoader,
    TokenIsolationError,
    TokenLoadError,
    TokenScopeError,
    UserOAuthToken,
    validate_scopes,
)

__all__ = [
    "ALLOWED_GMAIL_SCOPES",
    "ExecutionContext",
    "GmailBackend",
    "GmailMCPService",
    "GoogleApiGmailBackend",
    "PerUserTokenLoader",
    "TokenIsolationError",
    "TokenLoadError",
    "TokenScopeError",
    "ToolError",
    "UserOAuthToken",
    "create_server",
    "validate_scopes",
]

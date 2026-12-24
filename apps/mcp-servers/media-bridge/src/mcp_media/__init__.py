"""Scoped Seerr REST API MCP server for tea-agent."""

from mcp_media.client import (
    DEFAULT_SEERR_URL,
    HttpFetcher,
    InvalidArgumentsError,
    MediaBridgeError,
    MovieRequestResult,
    MovieSearchResult,
    SeerrClient,
    UpstreamError,
    validate_request_movie_args,
    validate_search_movies_args,
)
from mcp_media.server import (
    SERVICE_NAME,
    TOOL_DEFINITIONS,
    MediaMCPService,
    create_http_server,
)

__all__ = [
    "DEFAULT_SEERR_URL",
    "HttpFetcher",
    "InvalidArgumentsError",
    "MediaBridgeError",
    "MediaMCPService",
    "MovieRequestResult",
    "MovieSearchResult",
    "SERVICE_NAME",
    "SeerrClient",
    "TOOL_DEFINITIONS",
    "UpstreamError",
    "create_http_server",
    "validate_request_movie_args",
    "validate_search_movies_args",
]

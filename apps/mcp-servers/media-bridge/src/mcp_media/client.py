"""Strictly scoped Seerr REST API client for movie search and requests."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

DEFAULT_SEERR_URL = "http://seerr:5055"
MIN_RELEASE_YEAR = 1888
MAX_RELEASE_YEAR = 2100
MAX_QUERY_LENGTH = 200

# Seerr / Jellyseerr / Overseerr MediaStatus enum
MEDIA_STATUS_AVAILABLE = 5

# Seerr MediaRequestStatus enum
REQUEST_STATUS_MAP: dict[int, str] = {
    1: "pending",
    2: "approved",
    3: "declined",
    4: "failed",
    5: "completed",
}


class MediaBridgeError(Exception):
    """Base exception for mcp-media errors."""


class InvalidArgumentsError(MediaBridgeError):
    """Raised when tool arguments fail validation."""


class UpstreamError(MediaBridgeError):
    """Raised when Seerr is unreachable, misconfigured, or returns an error."""


@dataclass(frozen=True)
class MovieSearchResult:
    """Normalized movie search hit matching docs/contracts/mcp-tools.md."""

    tmdb_id: int
    title: str
    release_year: int | None
    overview: str
    available: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "tmdb_id": self.tmdb_id,
            "title": self.title,
            "release_year": self.release_year,
            "overview": self.overview,
            "available": self.available,
        }


@dataclass(frozen=True)
class MovieRequestResult:
    """Normalized movie request response matching docs/contracts/mcp-tools.md."""

    request_id: int | str
    tmdb_id: int
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "tmdb_id": self.tmdb_id,
            "status": self.status,
        }


class HttpFetcher(Protocol):
    """Injectable HTTP client returning (status_code, raw_body)."""

    def __call__(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: bytes | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, bytes]: ...


def _validate_seerr_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise UpstreamError("SEERR_URL must be a valid http:// or https:// URL")
    return base_url.rstrip("/")


def default_http_fetcher(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    body: bytes | None = None,
    timeout: float = 10.0,
) -> tuple[int, bytes]:
    """Execute an HTTP request using Python stdlib urllib after scheme validation."""
    _validate_seerr_url(url)
    req = urllib.request.Request(  # noqa: S310
        url, data=body, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        err_body = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), err_body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamError(f"Seerr upstream request failed: {exc}") from exc


def validate_search_movies_args(arguments: Any) -> tuple[str, int | None]:
    """Validate arguments for media.search_movies."""
    if not isinstance(arguments, dict):
        raise InvalidArgumentsError("'arguments' must be a JSON object")

    raw_query = arguments.get("query")
    if not isinstance(raw_query, str) or not raw_query.strip():
        raise InvalidArgumentsError("'query' must be a non-empty string")
    query = raw_query.strip()
    if len(query) > MAX_QUERY_LENGTH:
        raise InvalidArgumentsError(f"'query' must be at most {MAX_QUERY_LENGTH} characters")

    raw_year = arguments.get("year")
    year: int | None = None
    if raw_year is not None:
        if isinstance(raw_year, bool) or not isinstance(raw_year, int):
            raise InvalidArgumentsError("'year' must be an integer")
        if raw_year < MIN_RELEASE_YEAR or raw_year > MAX_RELEASE_YEAR:
            raise InvalidArgumentsError(
                f"'year' must be between {MIN_RELEASE_YEAR} and {MAX_RELEASE_YEAR} (got {raw_year})"
            )
        year = raw_year

    return query, year


def validate_request_movie_args(arguments: Any) -> int:
    """Validate arguments for media.request_movie."""
    if not isinstance(arguments, dict):
        raise InvalidArgumentsError("'arguments' must be a JSON object")

    raw_tmdb_id = arguments.get("tmdb_id")
    if isinstance(raw_tmdb_id, bool) or not isinstance(raw_tmdb_id, int) or raw_tmdb_id <= 0:
        raise InvalidArgumentsError("'tmdb_id' must be a positive integer")
    return raw_tmdb_id


def _parse_release_year(release_date: Any) -> int | None:
    if not isinstance(release_date, str) or len(release_date) < 4:
        return None
    prefix = release_date[:4]
    if not prefix.isdigit():
        return None
    return int(prefix)


def _is_media_available(item: dict[str, Any]) -> bool:
    media_info = item.get("mediaInfo")
    if not isinstance(media_info, dict):
        return False
    if media_info.get("available") is True:
        return True
    status = media_info.get("status")
    if status == MEDIA_STATUS_AVAILABLE:
        return True
    return isinstance(status, str) and status.strip().lower() == "available"


def _normalize_request_status(raw_status: Any) -> str:
    if isinstance(raw_status, int) and not isinstance(raw_status, bool):
        return REQUEST_STATUS_MAP.get(raw_status, f"status_{raw_status}")
    if isinstance(raw_status, str) and raw_status.strip():
        return raw_status.strip().lower()
    return "pending"


def _extract_upstream_message(raw_body: bytes) -> str:
    if not raw_body:
        return ""
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ""
    if isinstance(parsed, dict):
        msg = parsed.get("message") or parsed.get("error")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()[:200]
    return ""


class SeerrClient:
    """Scoped REST client communicating exclusively with the Seerr API."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_SEERR_URL,
        api_key: str = "",
        http_fetcher: HttpFetcher | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._base_url = _validate_seerr_url(base_url)
        self._api_key = api_key.strip()
        self._http_fetcher = http_fetcher or default_http_fetcher
        self._timeout = timeout

    def _build_headers(self, *, has_body: bool = False) -> dict[str, str]:
        if not self._api_key:
            raise UpstreamError("SEERR_API_KEY is not configured")
        headers = {
            "X-Api-Key": self._api_key,
            "Accept": "application/json",
            "User-Agent": "tea-agent-mcp-media/0.1",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query_params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        if query_params:
            url = f"{url}?{urllib.parse.urlencode(query_params, quote_via=urllib.parse.quote)}"

        encoded_body = json.dumps(json_body).encode("utf-8") if json_body is not None else None
        headers = self._build_headers(has_body=encoded_body is not None)

        status, raw_body = self._http_fetcher(
            method,
            url,
            headers=headers,
            body=encoded_body,
            timeout=self._timeout,
        )
        if status < 200 or status >= 300:
            detail = _extract_upstream_message(raw_body)
            suffix = f": {detail}" if detail else ""
            raise UpstreamError(f"Seerr API returned HTTP {status}{suffix}")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise UpstreamError("Seerr API returned invalid JSON") from exc

        if not isinstance(payload, dict):
            raise UpstreamError("Seerr API returned unexpected payload type")
        return payload

    def search_movies(self, *, query: str, year: int | None = None) -> list[MovieSearchResult]:
        """Search movies via Seerr GET /api/v1/search."""
        payload = self._request_json("GET", "/api/v1/search", query_params={"query": query})
        raw_results = payload.get("results")
        if not isinstance(raw_results, list):
            raise UpstreamError("Seerr search response missing 'results' list")

        movies: list[MovieSearchResult] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            media_type = item.get("mediaType")
            if media_type is not None and media_type != "movie":
                continue

            raw_id = item.get("id")
            if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
                continue

            release_year = _parse_release_year(item.get("releaseDate"))
            if year is not None and release_year != year:
                continue

            title = str(item.get("title") or item.get("originalTitle") or "").strip()
            overview = str(item.get("overview") or "").strip()
            movies.append(
                MovieSearchResult(
                    tmdb_id=raw_id,
                    title=title,
                    release_year=release_year,
                    overview=overview,
                    available=_is_media_available(item),
                )
            )
        return movies

    def request_movie(self, *, tmdb_id: int) -> MovieRequestResult:
        """Submit a movie request via Seerr POST /api/v1/request."""
        payload = self._request_json(
            "POST",
            "/api/v1/request",
            json_body={"mediaType": "movie", "mediaId": tmdb_id},
        )
        request_id = payload.get("id")
        if request_id is None or isinstance(request_id, bool):
            raise UpstreamError("Seerr request response missing 'id'")
        if not isinstance(request_id, (int, str)):
            raise UpstreamError("Seerr request response returned invalid 'id'")

        media_obj = payload.get("media")
        resp_tmdb_id = tmdb_id
        if isinstance(media_obj, dict):
            candidate = media_obj.get("tmdbId")
            if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 0:
                resp_tmdb_id = candidate

        status = _normalize_request_status(payload.get("status"))
        return MovieRequestResult(request_id=request_id, tmdb_id=resp_tmdb_id, status=status)

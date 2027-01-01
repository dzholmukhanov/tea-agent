"""Offline unit and live HTTP contract tests for mcp-weather and mcp-media."""

from __future__ import annotations

import http.client
import io
import json
import math
import sys
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WEATHER_SRC = REPO_ROOT / "apps/mcp-servers/weather/src"
MEDIA_SRC = REPO_ROOT / "apps/mcp-servers/media-bridge/src"
TESTS_DIR = REPO_ROOT / "tests"

for src_path in (WEATHER_SRC, MEDIA_SRC, TESTS_DIR):
    src_str = str(src_path)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)

from mcp_media.client import (  # noqa: E402
    InvalidArgumentsError as MediaInvalidArgsError,
)
from mcp_media.client import (  # noqa: E402
    SeerrClient,
    validate_request_movie_args,
    validate_search_movies_args,
)
from mcp_media.client import (  # noqa: E402
    UpstreamError as MediaUpstreamError,
)
from mcp_media.server import (  # noqa: E402
    MediaMCPService,
    MediaRequestHandler,
)
from mcp_media.server import (  # noqa: E402
    create_http_server as create_media_http_server,
)
from mcp_weather.providers import (  # noqa: E402
    WMO_WEATHER_CODES,
    ForecastResult,
    HourlyForecastPoint,
    OpenMeteoProvider,
    UnknownProviderError,
    WeatherProvider,
    WeatherProviderRegistry,
    create_default_registry,
    describe_wmo_code,
    validate_forecast_args,
)
from mcp_weather.providers import (  # noqa: E402
    InvalidArgumentsError as WeatherInvalidArgsError,
)
from mcp_weather.providers import (  # noqa: E402
    UpstreamError as WeatherUpstreamError,
)
from mcp_weather.server import (  # noqa: E402
    WeatherMCPService,
    WeatherRequestHandler,
)
from mcp_weather.server import (  # noqa: E402
    create_http_server as create_weather_http_server,
)
from test_invariants import validate_compose_document  # noqa: E402

PRIVATE_CONTEXT: dict[str, Any] = {
    "user_id": "alice",
    "telegram_user_id": 100000001,
    "chat_type": "private",
    "chat_id": 100000001,
    "role": "admin",
    "origin": "user_message",
}

GROUP_CONTEXT: dict[str, Any] = {
    "user_id": "bob",
    "telegram_user_id": 100000002,
    "chat_type": "group",
    "chat_id": -1001234567890,
    "role": "member",
    "origin": "user_message",
}

SCHEDULED_CONTEXT: dict[str, Any] = {
    "user_id": "scheduler",
    "telegram_user_id": 0,
    "chat_type": "scheduled",
    "chat_id": -1001234567890,
    "role": "system",
    "origin": "scheduled_job",
}


class _InMemorySocket:
    """In-memory socket adapter for testing BaseHTTPRequestHandler offline without TCP."""

    def __init__(self, request_bytes: bytes) -> None:
        self._in = io.BytesIO(request_bytes)
        self._out = io.BytesIO()

    def makefile(self, mode: str, *_args: Any, **_kwargs: Any) -> io.BytesIO:
        return self._in if "r" in mode else self._out

    def sendall(self, data: bytes) -> None:
        self._out.write(data)

    @property
    def response_bytes(self) -> bytes:
        return self._out.getvalue()


class _ResponseSocket:
    def __init__(self, raw_response: bytes) -> None:
        self._buf = io.BytesIO(raw_response)

    def makefile(self, _mode: str) -> io.BytesIO:
        return self._buf


def _dispatch_handler(
    handler_cls: type[Any],
    service: Any,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    body = raw_body
    headers = ["Host: localhost", "Accept: application/json"]
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers.append("Content-Type: application/json")
    elif raw_body is not None:
        headers.append("Content-Type: application/json")

    if body is not None:
        headers.append(f"Content-Length: {len(body)}")

    request_head = f"{method} {path} HTTP/1.1\r\n" + "\r\n".join(headers) + "\r\n\r\n"
    request_bytes = request_head.encode("utf-8") + (body or b"")

    sock = _InMemorySocket(request_bytes)
    fake_server = SimpleNamespace(service=service)
    handler_cls(sock, ("127.0.0.1", 50000), fake_server)

    response = http.client.HTTPResponse(_ResponseSocket(sock.response_bytes))
    response.begin()
    assert response.getheader("Content-Type") == "application/json; charset=utf-8"
    parsed_body = json.loads(response.read().decode("utf-8"))
    return int(response.status), parsed_body


def _sample_open_meteo_payload() -> dict[str, Any]:
    return {
        "timezone": "Europe/Berlin",
        "hourly": {
            "time": [
                "2026-05-01T08:00",
                "2026-05-01T09:00",
                "2026-05-01T10:00",
            ],
            "temperature_2m": [14.2, 16.5, 18.0],
            "precipitation": [0.0, 0.4, 1.8],
            "precipitation_probability": [5, 40, 85],
            "wind_speed_10m": [8.5, 12.1, 19.4],
            "weather_code": [0, 61, 95],
        },
    }


# ---------------------------------------------------------------------------
# mcp-weather unit tests
# ---------------------------------------------------------------------------


class TestWeatherProviders:
    def test_wmo_code_mapping_covers_standard_and_unknown_codes(self) -> None:
        assert describe_wmo_code(0) == "Clear sky"
        assert describe_wmo_code(2) == "Partly cloudy"
        assert describe_wmo_code(45) == "Fog"
        assert describe_wmo_code(61) == "Slight rain"
        assert describe_wmo_code(73) == "Moderate snowfall"
        assert describe_wmo_code(95) == "Thunderstorm"
        assert describe_wmo_code(99) == "Thunderstorm with heavy hail"
        assert describe_wmo_code(123) == "Unknown weather code (123)"
        assert describe_wmo_code(None) == "Unknown"
        assert describe_wmo_code(True) == "Unknown"  # type: ignore[arg-type]
        assert len(WMO_WEATHER_CODES) >= 28

    def test_open_meteo_parses_forecast_and_respects_hours_limit(self) -> None:
        captured: list[str] = []

        def fake_fetcher(
            url: str,
            *,
            headers: dict[str, str] | None = None,
            timeout: float = 10.0,
        ) -> tuple[int, bytes]:
            _ = headers, timeout
            captured.append(url)
            return 200, json.dumps(_sample_open_meteo_payload()).encode("utf-8")

        provider = OpenMeteoProvider(http_fetcher=fake_fetcher)
        result = provider.get_forecast(latitude=52.52, longitude=13.405, hours=2)

        assert len(captured) == 1
        parsed_url = urllib.parse.urlparse(captured[0])
        query = urllib.parse.parse_qs(parsed_url.query)
        assert parsed_url.scheme == "https"
        assert query["latitude"] == ["52.520000"]
        assert query["longitude"] == ["13.405000"]
        assert query["forecast_hours"] == ["2"]
        assert query["timezone"] == ["auto"]

        payload = result.to_dict()
        assert payload == {
            "provider": "open-meteo",
            "timezone": "Europe/Berlin",
            "hourly": [
                {
                    "time_iso": "2026-05-01T08:00",
                    "temp_c": 14.2,
                    "precip_mm": 0.0,
                    "precip_prob": 5,
                    "wind_kmh": 8.5,
                    "condition": "Clear sky",
                },
                {
                    "time_iso": "2026-05-01T09:00",
                    "temp_c": 16.5,
                    "precip_mm": 0.4,
                    "precip_prob": 40,
                    "wind_kmh": 12.1,
                    "condition": "Slight rain",
                },
            ],
        }

    def test_open_meteo_handles_legacy_keys_and_null_probability(self) -> None:
        legacy_payload = {
            "timezone": "UTC",
            "hourly": {
                "time": ["2026-05-01T00:00"],
                "temperature_2m": [10.0],
                "precipitation": [0.0],
                "precipitation_probability": [None],
                "windspeed_10m": [5.5],
                "weathercode": [3],
            },
        }
        provider = OpenMeteoProvider(
            http_fetcher=lambda url, **_: (200, json.dumps(legacy_payload).encode("utf-8"))
        )
        result = provider.get_forecast(latitude=0.0, longitude=0.0, hours=1)
        assert result.hourly[0].precip_prob == 0
        assert result.hourly[0].wind_kmh == 5.5
        assert result.hourly[0].condition == "Overcast"

    def test_open_meteo_upstream_errors(self) -> None:
        bad_status = OpenMeteoProvider(http_fetcher=lambda url, **_: (503, b"unavailable"))
        with pytest.raises(WeatherUpstreamError, match="HTTP 503"):
            bad_status.get_forecast(latitude=10.0, longitude=20.0, hours=6)

        bad_json = OpenMeteoProvider(http_fetcher=lambda url, **_: (200, b"{not-json"))
        with pytest.raises(WeatherUpstreamError, match="invalid JSON"):
            bad_json.get_forecast(latitude=10.0, longitude=20.0, hours=6)

        missing_hourly = OpenMeteoProvider(http_fetcher=lambda url, **_: (200, b"{}"))
        with pytest.raises(WeatherUpstreamError, match="missing 'hourly'"):
            missing_hourly.get_forecast(latitude=10.0, longitude=20.0, hours=6)

        short_array = {
            "timezone": "UTC",
            "hourly": {
                "time": ["2026-05-01T00:00", "2026-05-01T01:00"],
                "temperature_2m": [10.0],
                "precipitation": [0.0, 0.0],
                "precipitation_probability": [0, 0],
                "wind_speed_10m": [5.0, 6.0],
                "weather_code": [0, 1],
            },
        }
        mismatched = OpenMeteoProvider(
            http_fetcher=lambda url, **_: (200, json.dumps(short_array).encode("utf-8"))
        )
        with pytest.raises(WeatherUpstreamError, match="shorter than time list"):
            mismatched.get_forecast(latitude=10.0, longitude=20.0, hours=2)

    def test_custom_provider_registration_and_selection(self) -> None:
        class CustomRegionalProvider:
            @property
            def name(self) -> str:
                return "regional-mock"

            def get_forecast(
                self,
                *,
                latitude: float,
                longitude: float,
                hours: int = 24,
            ) -> ForecastResult:
                _ = latitude, longitude, hours
                return ForecastResult(
                    provider=self.name,
                    timezone="UTC",
                    hourly=[
                        HourlyForecastPoint(
                            time_iso="2026-05-01T12:00",
                            temp_c=21.5,
                            precip_mm=0.0,
                            precip_prob=10,
                            wind_kmh=7.0,
                            condition="Mainly clear",
                        )
                    ],
                )

        custom = CustomRegionalProvider()
        assert isinstance(custom, WeatherProvider)

        registry = create_default_registry(
            http_fetcher=lambda url, **_: (
                200,
                json.dumps(_sample_open_meteo_payload()).encode("utf-8"),
            )
        )
        registry.register(custom)
        assert registry.list_providers() == ["open-meteo", "regional-mock"]
        assert registry.get().name == "open-meteo"
        assert registry.get("regional-mock").name == "regional-mock"

        forecast = registry.get("regional-mock").get_forecast(
            latitude=40.0, longitude=-3.7, hours=1
        )
        assert forecast.provider == "regional-mock"
        assert forecast.hourly[0].temp_c == 21.5

        registry.register(custom, set_default=True)
        assert registry.default_provider == "regional-mock"

        with pytest.raises(UnknownProviderError, match="nonexistent"):
            registry.get("nonexistent")

    @pytest.mark.parametrize(
        "args",
        [
            {},
            {"latitude": 10.0},
            {"longitude": 10.0},
            {"latitude": -90.1, "longitude": 0.0},
            {"latitude": 90.1, "longitude": 0.0},
            {"latitude": 0.0, "longitude": -180.1},
            {"latitude": 0.0, "longitude": 180.1},
            {"latitude": math.nan, "longitude": 0.0},
            {"latitude": math.inf, "longitude": 0.0},
            {"latitude": True, "longitude": 0.0},
            {"latitude": "52.5", "longitude": 13.4},
            {"latitude": 52.5, "longitude": 13.4, "hours": 0},
            {"latitude": 52.5, "longitude": 13.4, "hours": -5},
            {"latitude": 52.5, "longitude": 13.4, "hours": 169},
            {"latitude": 52.5, "longitude": 13.4, "hours": 12.5},
            {"latitude": 52.5, "longitude": 13.4, "hours": True},
            {"latitude": 52.5, "longitude": 13.4, "provider": ""},
            {"latitude": 52.5, "longitude": 13.4, "provider": "   "},
            {"latitude": 52.5, "longitude": 13.4, "provider": 42},
        ],
    )
    def test_validate_forecast_args_rejects_invalid_inputs(self, args: dict[str, Any]) -> None:
        with pytest.raises(WeatherInvalidArgsError):
            validate_forecast_args(args)

    def test_validate_forecast_args_accepts_boundary_values(self) -> None:
        lat, lon, hours, provider = validate_forecast_args(
            {"latitude": -90, "longitude": 180, "hours": 168}
        )
        assert (lat, lon, hours, provider) == (-90.0, 180.0, 168, "open-meteo")


# ---------------------------------------------------------------------------
# mcp-weather live HTTP tests
# ---------------------------------------------------------------------------


class TestWeatherHTTPServer:
    def test_health_tools_and_forecast_endpoints(self) -> None:
        registry = create_default_registry(
            http_fetcher=lambda url, **_: (
                200,
                json.dumps(_sample_open_meteo_payload()).encode("utf-8"),
            )
        )
        service = WeatherMCPService(registry=registry)
        server = create_weather_http_server("127.0.0.1", 0, service=service)
        try:
            assert server.RequestHandlerClass is WeatherRequestHandler
            assert server.service is service
        finally:
            server.server_close()

        status, health = _dispatch_handler(WeatherRequestHandler, service, "/health")
        assert status == 200
        assert health == {"status": "ok", "service": "mcp-weather"}

        status, tools_resp = _dispatch_handler(WeatherRequestHandler, service, "/tools")
        assert status == 200
        assert len(tools_resp["tools"]) == 1
        assert tools_resp["tools"][0]["name"] == "weather.get_forecast"
        assert tools_resp["tools"][0]["scope"] == "shared"

        # Works in private, group, and scheduled contexts (shared scope)
        for ctx in (PRIVATE_CONTEXT, GROUP_CONTEXT, SCHEDULED_CONTEXT):
            status, resp = _dispatch_handler(
                WeatherRequestHandler,
                service,
                "/tools/weather.get_forecast",
                method="POST",
                payload={
                    "context": ctx,
                    "arguments": {"latitude": 52.52, "longitude": 13.405, "hours": 3},
                    "hitl_approved": False,
                },
            )
            assert status == 200
            assert resp["ok"] is True
            assert resp["result"]["provider"] == "open-meteo"
            assert len(resp["result"]["hourly"]) == 3
            assert resp["result"]["hourly"][2]["condition"] == "Thunderstorm"

    def test_http_error_codes(self) -> None:
        def failing_fetcher(
            url: str,
            *,
            headers: dict[str, str] | None = None,
            timeout: float = 10.0,
        ) -> tuple[int, bytes]:
            _ = url, headers, timeout
            return 500, b"upstream down"

        registry = WeatherProviderRegistry()
        registry.register(OpenMeteoProvider(http_fetcher=failing_fetcher))
        service = WeatherMCPService(registry=registry)

        # Missing context -> 403 FORBIDDEN
        status, body = _dispatch_handler(
            WeatherRequestHandler,
            service,
            "/tools/weather.get_forecast",
            method="POST",
            payload={"arguments": {"latitude": 1.0, "longitude": 2.0}},
        )
        assert status == 403
        assert body["ok"] is False
        assert body["error"]["code"] == "FORBIDDEN"

        # Invalid args -> 400 INVALID_ARGS
        status, body = _dispatch_handler(
            WeatherRequestHandler,
            service,
            "/tools/weather.get_forecast",
            method="POST",
            payload={
                "context": PRIVATE_CONTEXT,
                "arguments": {"latitude": 999.0, "longitude": 0.0},
            },
        )
        assert status == 400
        assert body["error"]["code"] == "INVALID_ARGS"

        # Unknown provider -> 400 INVALID_ARGS
        status, body = _dispatch_handler(
            WeatherRequestHandler,
            service,
            "/tools/weather.get_forecast",
            method="POST",
            payload={
                "context": PRIVATE_CONTEXT,
                "arguments": {"latitude": 10.0, "longitude": 20.0, "provider": "unknown"},
            },
        )
        assert status == 400
        assert body["error"]["code"] == "INVALID_ARGS"

        # Malformed JSON -> 400 INVALID_ARGS
        status, body = _dispatch_handler(
            WeatherRequestHandler,
            service,
            "/tools/weather.get_forecast",
            method="POST",
            raw_body=b"{invalid",
        )
        assert status == 400
        assert body["error"]["code"] == "INVALID_ARGS"

        # Unknown tool -> 404 NOT_FOUND
        status, body = _dispatch_handler(
            WeatherRequestHandler,
            service,
            "/tools/weather.nonexistent",
            method="POST",
            payload={"context": PRIVATE_CONTEXT, "arguments": {}},
        )
        assert status == 404
        assert body["error"]["code"] == "NOT_FOUND"

        # Unknown GET endpoint -> 404 NOT_FOUND
        status, body = _dispatch_handler(WeatherRequestHandler, service, "/unknown")
        assert status == 404
        assert body["error"]["code"] == "NOT_FOUND"

        # Upstream failure -> 502 UPSTREAM_ERROR
        status, body = _dispatch_handler(
            WeatherRequestHandler,
            service,
            "/tools/weather.get_forecast",
            method="POST",
            payload={
                "context": PRIVATE_CONTEXT,
                "arguments": {"latitude": 10.0, "longitude": 20.0},
            },
        )
        assert status == 502
        assert body["ok"] is False
        assert body["error"]["code"] == "UPSTREAM_ERROR"


# ---------------------------------------------------------------------------
# mcp-media unit tests
# ---------------------------------------------------------------------------


class TestSeerrClient:
    def test_search_movies_payload_headers_and_filtering(self) -> None:
        calls: list[dict[str, Any]] = []
        seerr_response = {
            "page": 1,
            "totalPages": 1,
            "totalResults": 4,
            "results": [
                {
                    "id": 27205,
                    "mediaType": "movie",
                    "title": "Inception",
                    "releaseDate": "2010-07-16",
                    "overview": "A thief enters dreams.",
                    "mediaInfo": {"status": 5},
                },
                {
                    "id": 157336,
                    "mediaType": "movie",
                    "title": "Interstellar",
                    "releaseDate": "2014-11-05",
                    "overview": "Explorers travel through a wormhole.",
                    "mediaInfo": {"status": 2},
                },
                {
                    "id": 99999,
                    "mediaType": "tv",
                    "name": "Some Series",
                    "firstAirDate": "2010-01-01",
                },
                {
                    "id": 88888,
                    "mediaType": "person",
                    "name": "Director Person",
                },
            ],
        }

        def fake_fetcher(
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            body: bytes | None = None,
            timeout: float = 10.0,
        ) -> tuple[int, bytes]:
            calls.append({"method": method, "url": url, "headers": headers, "body": body})
            _ = timeout
            return 200, json.dumps(seerr_response).encode("utf-8")

        client = SeerrClient(
            base_url="http://seerr:5055/",
            api_key="test-seerr-key",
            http_fetcher=fake_fetcher,
        )

        all_movies = client.search_movies(query="In")
        assert len(calls) == 1
        assert calls[0]["method"] == "GET"
        assert calls[0]["url"] == "http://seerr:5055/api/v1/search?query=In"
        assert calls[0]["headers"]["X-Api-Key"] == "test-seerr-key"
        assert calls[0]["body"] is None
        assert [m.to_dict() for m in all_movies] == [
            {
                "tmdb_id": 27205,
                "title": "Inception",
                "release_year": 2010,
                "overview": "A thief enters dreams.",
                "available": True,
            },
            {
                "tmdb_id": 157336,
                "title": "Interstellar",
                "release_year": 2014,
                "overview": "Explorers travel through a wormhole.",
                "available": False,
            },
        ]

        filtered = client.search_movies(query="In", year=2010)
        assert [m.tmdb_id for m in filtered] == [27205]

        client.search_movies(query="Dune Part Two")
        assert calls[-1]["url"] == "http://seerr:5055/api/v1/search?query=Dune%20Part%20Two"

    def test_request_movie_sends_exact_seerr_payload_and_api_key(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_fetcher(
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            body: bytes | None = None,
            timeout: float = 10.0,
        ) -> tuple[int, bytes]:
            calls.append({"method": method, "url": url, "headers": headers, "body": body})
            _ = timeout
            return (
                201,
                json.dumps(
                    {
                        "id": 42,
                        "status": 2,
                        "type": "movie",
                        "media": {"tmdbId": 27205, "status": 2},
                    }
                ).encode("utf-8"),
            )

        client = SeerrClient(
            base_url="http://seerr:5055",
            api_key="test-seerr-key",
            http_fetcher=fake_fetcher,
        )
        result = client.request_movie(tmdb_id=27205)

        assert len(calls) == 1
        assert calls[0]["method"] == "POST"
        assert calls[0]["url"] == "http://seerr:5055/api/v1/request"
        assert calls[0]["headers"]["X-Api-Key"] == "test-seerr-key"
        assert calls[0]["headers"]["Content-Type"] == "application/json"
        assert json.loads(calls[0]["body"].decode("utf-8")) == {
            "mediaType": "movie",
            "mediaId": 27205,
        }
        assert result.to_dict() == {"request_id": 42, "tmdb_id": 27205, "status": "approved"}

    def test_seerr_upstream_errors_never_leak_api_key(self) -> None:
        secret_key = "super-secret-seerr-key-value"

        no_key_client = SeerrClient(
            base_url="http://seerr:5055",
            api_key="",
            http_fetcher=lambda *a, **kw: (200, b"{}"),
        )
        with pytest.raises(MediaUpstreamError, match="SEERR_API_KEY is not configured"):
            no_key_client.search_movies(query="Dune")

        err_client = SeerrClient(
            base_url="http://seerr:5055",
            api_key=secret_key,
            http_fetcher=lambda *a, **kw: (
                409,
                json.dumps({"message": "Media already requested"}).encode("utf-8"),
            ),
        )
        with pytest.raises(MediaUpstreamError) as exc_info:
            err_client.request_movie(tmdb_id=27205)
        assert "HTTP 409" in str(exc_info.value)
        assert "Media already requested" in str(exc_info.value)
        assert secret_key not in str(exc_info.value)

        bad_json_client = SeerrClient(
            base_url="http://seerr:5055",
            api_key=secret_key,
            http_fetcher=lambda *a, **kw: (200, b"not-json"),
        )
        with pytest.raises(MediaUpstreamError, match="invalid JSON"):
            bad_json_client.search_movies(query="Dune")

        with pytest.raises(MediaUpstreamError, match="valid http:// or https://"):
            SeerrClient(base_url="ftp://seerr:5055", api_key=secret_key)

    @pytest.mark.parametrize(
        "args",
        [
            {},
            {"query": ""},
            {"query": "   "},
            {"query": 123},
            {"query": "x" * 201},
            {"query": "Dune", "year": "2021"},
            {"query": "Dune", "year": True},
            {"query": "Dune", "year": 1800},
            {"query": "Dune", "year": 2200},
        ],
    )
    def test_validate_search_movies_args_rejects_invalid(self, args: dict[str, Any]) -> None:
        with pytest.raises(MediaInvalidArgsError):
            validate_search_movies_args(args)

    @pytest.mark.parametrize(
        "args",
        [
            {},
            {"tmdb_id": 0},
            {"tmdb_id": -5},
            {"tmdb_id": True},
            {"tmdb_id": "27205"},
            {"tmdb_id": 27205.5},
        ],
    )
    def test_validate_request_movie_args_rejects_invalid(self, args: dict[str, Any]) -> None:
        with pytest.raises(MediaInvalidArgsError):
            validate_request_movie_args(args)


# ---------------------------------------------------------------------------
# mcp-media live HTTP tests
# ---------------------------------------------------------------------------


class TestMediaHTTPServer:
    def test_health_tools_search_and_request_endpoints(self) -> None:
        def fake_fetcher(
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            body: bytes | None = None,
            timeout: float = 10.0,
        ) -> tuple[int, bytes]:
            _ = timeout
            assert headers["X-Api-Key"] == "demo-key"
            if method == "GET" and "/api/v1/search" in url:
                return (
                    200,
                    json.dumps(
                        {
                            "results": [
                                {
                                    "id": 603,
                                    "mediaType": "movie",
                                    "title": "The Matrix",
                                    "releaseDate": "1999-03-31",
                                    "overview": "A hacker learns the truth.",
                                    "mediaInfo": {"status": 5},
                                }
                            ]
                        }
                    ).encode("utf-8"),
                )
            if method == "POST" and url.endswith("/api/v1/request"):
                req_body = json.loads((body or b"{}").decode("utf-8"))
                assert req_body == {"mediaType": "movie", "mediaId": 603}
                return (
                    201,
                    json.dumps(
                        {
                            "id": 101,
                            "status": 1,
                            "media": {"tmdbId": 603},
                        }
                    ).encode("utf-8"),
                )
            return 404, b"{}"

        client = SeerrClient(
            base_url="http://seerr:5055",
            api_key="demo-key",
            http_fetcher=fake_fetcher,
        )
        service = MediaMCPService(client=client)
        server = create_media_http_server("127.0.0.1", 0, service=service)
        try:
            assert server.RequestHandlerClass is MediaRequestHandler
            assert server.service is service
        finally:
            server.server_close()

        status, health = _dispatch_handler(MediaRequestHandler, service, "/health")
        assert status == 200
        assert health == {"status": "ok", "service": "mcp-media"}

        status, tools_resp = _dispatch_handler(MediaRequestHandler, service, "/tools")
        assert status == 200
        tool_names = [tool["name"] for tool in tools_resp["tools"]]
        assert tool_names == ["media.search_movies", "media.request_movie"]
        assert all(tool["scope"] == "shared" for tool in tools_resp["tools"])

        status, search_resp = _dispatch_handler(
            MediaRequestHandler,
            service,
            "/tools/media.search_movies",
            method="POST",
            payload={
                "context": GROUP_CONTEXT,
                "arguments": {"query": "Matrix", "year": 1999},
                "hitl_approved": False,
            },
        )
        assert status == 200
        assert search_resp == {
            "ok": True,
            "result": {
                "results": [
                    {
                        "tmdb_id": 603,
                        "title": "The Matrix",
                        "release_year": 1999,
                        "overview": "A hacker learns the truth.",
                        "available": True,
                    }
                ]
            },
        }

        status, req_resp = _dispatch_handler(
            MediaRequestHandler,
            service,
            "/tools/media.request_movie",
            method="POST",
            payload={
                "context": PRIVATE_CONTEXT,
                "arguments": {"tmdb_id": 603},
                "hitl_approved": False,
            },
        )
        assert status == 200
        assert req_resp == {
            "ok": True,
            "result": {"request_id": 101, "tmdb_id": 603, "status": "pending"},
        }

    def test_media_http_error_codes(self) -> None:
        client = SeerrClient(
            base_url="http://seerr:5055",
            api_key="demo-key",
            http_fetcher=lambda *a, **kw: (502, b'{"message": "bad gateway"}'),
        )
        service = MediaMCPService(client=client)

        status, body = _dispatch_handler(
            MediaRequestHandler,
            service,
            "/tools/media.search_movies",
            method="POST",
            payload={"context": {"chat_type": "invalid"}, "arguments": {"query": "Dune"}},
        )
        assert status == 403
        assert body["error"]["code"] == "FORBIDDEN"

        status, body = _dispatch_handler(
            MediaRequestHandler,
            service,
            "/tools/media.request_movie",
            method="POST",
            payload={"context": PRIVATE_CONTEXT, "arguments": {"tmdb_id": -1}},
        )
        assert status == 400
        assert body["error"]["code"] == "INVALID_ARGS"

        status, body = _dispatch_handler(
            MediaRequestHandler,
            service,
            "/tools/media.delete_everything",
            method="POST",
            payload={"context": PRIVATE_CONTEXT, "arguments": {}},
        )
        assert status == 404
        assert body["error"]["code"] == "NOT_FOUND"

        status, body = _dispatch_handler(
            MediaRequestHandler,
            service,
            "/tools/media.search_movies",
            method="POST",
            payload={"context": PRIVATE_CONTEXT, "arguments": {"query": "Dune"}},
        )
        assert status == 502
        assert body["error"]["code"] == "UPSTREAM_ERROR"
        assert "demo-key" not in body["error"]["message"]


# ---------------------------------------------------------------------------
# Isolation & hardening checks for both services
# ---------------------------------------------------------------------------


class TestServiceBoundariesAndHardening:
    def test_media_bridge_has_zero_references_to_internal_media_daemons_or_data(self) -> None:
        media_dir = REPO_ROOT / "apps/mcp-servers/media-bridge"
        forbidden_tokens = ("radarr", "prowlarr", "bazarr", "qbittorrent", "/data")
        files = [
            p
            for p in media_dir.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
        ]
        assert files, "Expected files under apps/mcp-servers/media-bridge"

        for file_path in files:
            content = file_path.read_text(encoding="utf-8").lower()
            for token in forbidden_tokens:
                assert token not in content, (
                    f"Forbidden reference {token!r} found in {file_path.relative_to(REPO_ROOT)}"
                )

    def test_dockerfiles_enforce_non_root_assistant_uid(self) -> None:
        for svc_dir in ("weather", "media-bridge"):
            dockerfile = REPO_ROOT / "apps/mcp-servers" / svc_dir / "Dockerfile"
            text = dockerfile.read_text(encoding="utf-8")
            assert "ARG ASSISTANT_UID=10001" in text
            assert "ARG ASSISTANT_GID=10001" in text
            assert "USER ${ASSISTANT_UID}:${ASSISTANT_GID}" in text
            assert "HEALTHCHECK" in text

    def test_proposed_compose_snippets_satisfy_hard_invariants(self) -> None:
        compose_yaml = """
networks:
  assistant_internal:
    internal: true
  media_bridge:
    internal: true

services:
  mcp-weather:
    build:
      context: ./apps/mcp-servers/weather
    profiles:
      - assistant
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    read_only: true
    tmpfs:
      - /tmp
    restart: unless-stopped
    user: "${ASSISTANT_UID:-10001}:${ASSISTANT_GID:-10001}"
    environment:
      TZ: "${TZ:-UTC}"
      HOST: "0.0.0.0"
      PORT: "8003"
      WEATHER_PROVIDER: "${WEATHER_PROVIDER:-open-meteo}"
    networks:
      - assistant_internal

  mcp-media:
    build:
      context: ./apps/mcp-servers/media-bridge
    profiles:
      - assistant
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    read_only: true
    tmpfs:
      - /tmp
    restart: unless-stopped
    user: "${ASSISTANT_UID:-10001}:${ASSISTANT_GID:-10001}"
    environment:
      TZ: "${TZ:-UTC}"
      HOST: "0.0.0.0"
      PORT: "8004"
      SEERR_URL: "${SEERR_URL:-http://seerr:5055}"
      SEERR_API_KEY: "${SEERR_API_KEY:-}"
    networks:
      - assistant_internal
      - media_bridge
"""
        doc = yaml.safe_load(compose_yaml)
        assert validate_compose_document(doc, is_root=True) == []

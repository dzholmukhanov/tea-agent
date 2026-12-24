"""Pluggable weather provider protocol, registry, and Open-Meteo implementation."""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

DEFAULT_PROVIDER_NAME = "open-meteo"
DEFAULT_OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
DEFAULT_FORECAST_HOURS = 24
MIN_FORECAST_HOURS = 1
MAX_FORECAST_HOURS = 168

WMO_WEATHER_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snowfall",
    73: "Moderate snowfall",
    75: "Heavy snowfall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}


class WeatherError(Exception):
    """Base error for weather MCP server failures."""


class InvalidArgumentsError(WeatherError):
    """Raised when tool arguments fail validation."""


class UnknownProviderError(InvalidArgumentsError):
    """Raised when a requested weather provider is not registered."""


class UpstreamError(WeatherError):
    """Raised when an upstream weather provider call fails or returns invalid data."""


@dataclass(frozen=True)
class HourlyForecastPoint:
    """Normalized hourly forecast entry matching docs/contracts/mcp-tools.md."""

    time_iso: str
    temp_c: float
    precip_mm: float
    precip_prob: int
    wind_kmh: float
    condition: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "time_iso": self.time_iso,
            "temp_c": self.temp_c,
            "precip_mm": self.precip_mm,
            "precip_prob": self.precip_prob,
            "wind_kmh": self.wind_kmh,
            "condition": self.condition,
        }


@dataclass(frozen=True)
class ForecastResult:
    """Normalized weather forecast response matching docs/contracts/mcp-tools.md."""

    provider: str
    timezone: str
    hourly: list[HourlyForecastPoint]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "timezone": self.timezone,
            "hourly": [point.to_dict() for point in self.hourly],
        }


class HttpFetcher(Protocol):
    """Injectable HTTP GET fetcher returning (status_code, raw_body)."""

    def __call__(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, bytes]: ...


@runtime_checkable
class WeatherProvider(Protocol):
    """Pluggable interface for weather forecast providers."""

    @property
    def name(self) -> str:
        """Unique lowercase identifier for this provider (e.g. 'open-meteo')."""
        ...

    def get_forecast(
        self,
        *,
        latitude: float,
        longitude: float,
        hours: int = DEFAULT_FORECAST_HOURS,
    ) -> ForecastResult:
        """Fetch and normalize an hourly weather forecast."""
        ...


def describe_wmo_code(code: int | None) -> str:
    """Translate a WMO weather interpretation code into a human-readable condition."""
    if code is None or isinstance(code, bool):
        return "Unknown"
    try:
        numeric_code = int(code)
    except (TypeError, ValueError):
        return "Unknown"
    return WMO_WEATHER_CODES.get(numeric_code, f"Unknown weather code ({numeric_code})")


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise UpstreamError(f"Unsupported weather provider URL: {url!r}")
    return url


def default_http_fetcher(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, bytes]:
    """Fetch a URL using Python stdlib urllib after strict scheme validation."""
    safe_url = _validate_http_url(url)
    request_headers = headers or {
        "Accept": "application/json",
        "User-Agent": "tea-agent-mcp-weather/0.1",
    }
    req = urllib.request.Request(  # noqa: S310
        safe_url,
        headers=request_headers,
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamError(f"Weather upstream request failed: {exc}") from exc


def _validate_coordinate(value: Any, *, field: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidArgumentsError(f"'{field}' must be a finite number")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise InvalidArgumentsError(f"'{field}' must be a finite number")
    if numeric < minimum or numeric > maximum:
        raise InvalidArgumentsError(
            f"'{field}' must be between {minimum:g} and {maximum:g} (got {numeric})"
        )
    return numeric


def validate_forecast_args(
    arguments: dict[str, Any],
    *,
    default_provider: str = DEFAULT_PROVIDER_NAME,
) -> tuple[float, float, int, str]:
    """Validate and normalize arguments for weather.get_forecast."""
    if not isinstance(arguments, dict):
        raise InvalidArgumentsError("'arguments' must be a JSON object")

    if "latitude" not in arguments:
        raise InvalidArgumentsError("Missing required argument 'latitude'")
    if "longitude" not in arguments:
        raise InvalidArgumentsError("Missing required argument 'longitude'")

    latitude = _validate_coordinate(
        arguments["latitude"], field="latitude", minimum=-90.0, maximum=90.0
    )
    longitude = _validate_coordinate(
        arguments["longitude"], field="longitude", minimum=-180.0, maximum=180.0
    )

    raw_hours = arguments.get("hours", DEFAULT_FORECAST_HOURS)
    if isinstance(raw_hours, bool) or not isinstance(raw_hours, int):
        raise InvalidArgumentsError("'hours' must be an integer")
    if raw_hours < MIN_FORECAST_HOURS or raw_hours > MAX_FORECAST_HOURS:
        raise InvalidArgumentsError(
            f"'hours' must be between {MIN_FORECAST_HOURS} and {MAX_FORECAST_HOURS} "
            f"(got {raw_hours})"
        )

    raw_provider = arguments.get("provider", default_provider)
    if raw_provider is None:
        provider_name = default_provider
    elif isinstance(raw_provider, str) and raw_provider.strip():
        provider_name = raw_provider.strip().lower()
    else:
        raise InvalidArgumentsError("'provider' must be a non-empty string")

    return latitude, longitude, raw_hours, provider_name


def _as_float(value: Any, *, field: str, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UpstreamError(f"Upstream weather field '{field}' must be numeric")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise UpstreamError(f"Upstream weather field '{field}' must be finite")
    return numeric


def _as_prob(value: Any) -> int:
    if value is None:
        return 0
    numeric = _as_float(value, field="precipitation_probability", default=0.0)
    clamped = max(0.0, min(100.0, numeric))
    return round(clamped)


class OpenMeteoProvider:
    """Default weather provider using the keyless Open-Meteo Forecast API."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OPEN_METEO_URL,
        http_fetcher: HttpFetcher | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._base_url = _validate_http_url(base_url).rstrip("?")
        self._http_fetcher = http_fetcher or default_http_fetcher
        self._timeout = timeout

    @property
    def name(self) -> str:
        return DEFAULT_PROVIDER_NAME

    def get_forecast(
        self,
        *,
        latitude: float,
        longitude: float,
        hours: int = DEFAULT_FORECAST_HOURS,
    ) -> ForecastResult:
        query = urllib.parse.urlencode(
            {
                "latitude": f"{latitude:.6f}",
                "longitude": f"{longitude:.6f}",
                "hourly": (
                    "temperature_2m,precipitation,precipitation_probability,"
                    "wind_speed_10m,weather_code"
                ),
                "forecast_hours": str(hours),
                "timezone": "auto",
            }
        )
        url = f"{self._base_url}?{query}"
        status, raw_body = self._http_fetcher(
            url,
            headers={"Accept": "application/json", "User-Agent": "tea-agent-mcp-weather/0.1"},
            timeout=self._timeout,
        )
        if status < 200 or status >= 300:
            raise UpstreamError(f"Open-Meteo API returned HTTP {status}")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise UpstreamError("Open-Meteo API returned invalid JSON") from exc

        if not isinstance(payload, dict):
            raise UpstreamError("Open-Meteo API returned unexpected payload type")

        return self._parse_response(payload, hours=hours)

    def _parse_response(self, payload: dict[str, Any], *, hours: int) -> ForecastResult:
        timezone_name = str(payload.get("timezone") or "UTC")
        hourly = payload.get("hourly")
        if not isinstance(hourly, dict):
            raise UpstreamError("Open-Meteo response missing 'hourly' object")

        times = hourly.get("time")
        temps = hourly.get("temperature_2m")
        precips = hourly.get("precipitation")
        precip_probs = hourly.get("precipitation_probability")
        winds = hourly.get("wind_speed_10m", hourly.get("windspeed_10m"))
        codes = hourly.get("weather_code", hourly.get("weathercode"))

        required_series = {
            "time": times,
            "temperature_2m": temps,
            "precipitation": precips,
            "precipitation_probability": precip_probs,
            "wind_speed_10m": winds,
            "weather_code": codes,
        }
        for key, series in required_series.items():
            if not isinstance(series, list):
                raise UpstreamError(f"Open-Meteo response missing hourly list '{key}'")

        count = min(len(times), hours)
        for key, series in required_series.items():
            if len(series) < count:
                raise UpstreamError(
                    f"Open-Meteo hourly list '{key}' shorter than time list "
                    f"({len(series)} < {count})"
                )

        points: list[HourlyForecastPoint] = []
        for idx in range(count):
            time_val = times[idx]
            if not isinstance(time_val, str) or not time_val.strip():
                raise UpstreamError("Open-Meteo hourly 'time' contains invalid timestamp")
            points.append(
                HourlyForecastPoint(
                    time_iso=time_val,
                    temp_c=_as_float(temps[idx], field="temperature_2m"),
                    precip_mm=_as_float(precips[idx], field="precipitation"),
                    precip_prob=_as_prob(precip_probs[idx]),
                    wind_kmh=_as_float(winds[idx], field="wind_speed_10m"),
                    condition=describe_wmo_code(codes[idx]),
                )
            )

        return ForecastResult(provider=self.name, timezone=timezone_name, hourly=points)


class WeatherProviderRegistry:
    """Registry managing pluggable WeatherProvider implementations."""

    def __init__(self, *, default_provider: str = DEFAULT_PROVIDER_NAME) -> None:
        self._providers: dict[str, WeatherProvider] = {}
        self._default_provider = default_provider.strip().lower()

    @property
    def default_provider(self) -> str:
        return self._default_provider

    def register(self, provider: WeatherProvider, *, set_default: bool = False) -> None:
        name = provider.name.strip().lower()
        if not name:
            raise ValueError("Weather provider name must be a non-empty string")
        self._providers[name] = provider
        if set_default:
            self._default_provider = name

    def get(self, name: str | None = None) -> WeatherProvider:
        target = (name or self._default_provider).strip().lower()
        provider = self._providers.get(target)
        if provider is None:
            available = ", ".join(self.list_providers()) or "(none)"
            raise UnknownProviderError(
                f"Unknown weather provider {target!r}. Registered providers: {available}"
            )
        return provider

    def list_providers(self) -> list[str]:
        return sorted(self._providers)


def create_default_registry(
    *,
    default_provider: str = DEFAULT_PROVIDER_NAME,
    open_meteo_url: str = DEFAULT_OPEN_METEO_URL,
    http_fetcher: HttpFetcher | None = None,
) -> WeatherProviderRegistry:
    """Build a registry pre-populated with the default Open-Meteo provider."""
    registry = WeatherProviderRegistry(default_provider=default_provider)
    registry.register(OpenMeteoProvider(base_url=open_meteo_url, http_fetcher=http_fetcher))
    return registry

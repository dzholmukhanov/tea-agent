"""Shared weather forecast MCP server with pluggable providers."""

from mcp_weather.providers import (
    WMO_WEATHER_CODES,
    ForecastResult,
    HourlyForecastPoint,
    HttpFetcher,
    InvalidArgumentsError,
    OpenMeteoProvider,
    UnknownProviderError,
    UpstreamError,
    WeatherError,
    WeatherProvider,
    WeatherProviderRegistry,
    create_default_registry,
    describe_wmo_code,
    validate_forecast_args,
)
from mcp_weather.server import (
    SERVICE_NAME,
    TOOL_DEFINITIONS,
    WeatherMCPService,
    create_http_server,
)

__all__ = [
    "ForecastResult",
    "HourlyForecastPoint",
    "HttpFetcher",
    "InvalidArgumentsError",
    "OpenMeteoProvider",
    "SERVICE_NAME",
    "TOOL_DEFINITIONS",
    "UnknownProviderError",
    "UpstreamError",
    "WMO_WEATHER_CODES",
    "WeatherError",
    "WeatherMCPService",
    "WeatherProvider",
    "WeatherProviderRegistry",
    "create_default_registry",
    "create_http_server",
    "describe_wmo_code",
    "validate_forecast_args",
]

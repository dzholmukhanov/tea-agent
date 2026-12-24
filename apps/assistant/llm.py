"""Direct LLM provider factory enforcing privacy defaults (LangSmith disabled)."""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from .auth import ToolDefinition

LLMProvider = Literal["anthropic", "openai", "google", "ollama"]
VALID_PROVIDERS: frozenset[str] = frozenset({"anthropic", "openai", "google", "ollama"})

DEFAULT_MODELS: dict[str, str] = {
    "anthropic": "claude-sonnet-4-20250514",
    "openai": "gpt-4o-mini",
    "google": "gemini-2.5-flash",
    "ollama": "llama3.2",
}

DEFAULT_OLLAMA_BASE_URL = "http://host.docker.internal:11434/v1"


class LLMConfigError(ValueError):
    """Raised when LLM provider configuration is invalid or missing."""


@dataclass(frozen=True)
class ToolCall:
    """Normalized tool invocation emitted by an LLM response."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LLMResponse:
    """Normalized assistant reply from an LLM backend."""

    content: str
    tool_calls: tuple[ToolCall, ...] = ()


class LLMBackend(Protocol):
    """Minimal chat model protocol consumed by AssistantOrchestrator."""

    def generate(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[ToolDefinition],
    ) -> LLMResponse: ...


def _parse_bool(raw: str | None, *, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return default


def enforce_privacy_defaults(env: MutableMapping[str, str] | None = None) -> dict[str, str]:
    """Ensure LangSmith tracing and third-party gateways stay disabled by default.

    Returns the effective privacy-relevant environment settings.
    """
    target = os.environ if env is None else env
    tracing = _parse_bool(target.get("LANGSMITH_TRACING"), default=False)
    gateway = target.get("LANGSMITH_GATEWAY", "").strip()

    if not tracing:
        target["LANGSMITH_TRACING"] = "false"
        target["LANGCHAIN_TRACING_V2"] = "false"
    if not gateway:
        target["LANGSMITH_GATEWAY"] = ""

    return {
        "LANGSMITH_TRACING": target["LANGSMITH_TRACING"],
        "LANGCHAIN_TRACING_V2": target.get("LANGCHAIN_TRACING_V2", "false"),
        "LANGSMITH_GATEWAY": target["LANGSMITH_GATEWAY"],
    }


@dataclass(frozen=True)
class LLMConfig:
    """Direct provider configuration parsed from environment variables."""

    provider: LLMProvider
    model: str
    api_key: str | None = None
    base_url: str | None = None
    temperature: float = 0.0
    langsmith_tracing: bool = False
    langsmith_gateway: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> LLMConfig:
        source = os.environ if env is None else env
        provider = source.get("LLM_PROVIDER", "anthropic").strip().lower()
        if provider not in VALID_PROVIDERS:
            raise LLMConfigError(
                f"Unsupported LLM_PROVIDER {provider!r}; expected one of {sorted(VALID_PROVIDERS)}"
            )

        model = source.get("LLM_MODEL", "").strip() or DEFAULT_MODELS[provider]
        langsmith_tracing = _parse_bool(source.get("LANGSMITH_TRACING"), default=False)
        langsmith_gateway = source.get("LANGSMITH_GATEWAY", "").strip()

        api_key: str | None = None
        base_url: str | None = None
        if provider == "anthropic":
            api_key = source.get("ANTHROPIC_API_KEY", "").strip() or None
        elif provider == "openai":
            api_key = source.get("OPENAI_API_KEY", "").strip() or None
        elif provider == "google":
            api_key = source.get("GOOGLE_API_KEY", "").strip() or None
        elif provider == "ollama":
            base_url = source.get("OLLAMA_BASE_URL", "").strip() or DEFAULT_OLLAMA_BASE_URL
            parsed = urlsplit(base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise LLMConfigError(f"Invalid OLLAMA_BASE_URL: {base_url!r}")
            api_key = source.get("OLLAMA_API_KEY", "").strip() or "ollama"

        return cls(
            provider=provider,  # type: ignore[arg-type]
            model=model,
            api_key=api_key,
            base_url=base_url,
            langsmith_tracing=langsmith_tracing,
            langsmith_gateway=langsmith_gateway,
        )


def create_chat_model(
    config: LLMConfig,
    *,
    importer: Callable[[str], Any] | None = None,
    env: MutableMapping[str, str] | None = None,
) -> Any:
    """Instantiate an official LangChain provider chat model for direct LLM calls."""
    target_env = os.environ if env is None else env
    if not config.langsmith_tracing:
        target_env["LANGSMITH_TRACING"] = "false"
        target_env["LANGCHAIN_TRACING_V2"] = "false"
    if not config.langsmith_gateway:
        target_env["LANGSMITH_GATEWAY"] = ""

    load_module = importer or importlib.import_module

    if config.provider == "anthropic":
        if not config.api_key:
            raise LLMConfigError("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
        mod = load_module("langchain_anthropic")
        return mod.ChatAnthropic(
            model=config.model,
            api_key=config.api_key,
            temperature=config.temperature,
        )

    if config.provider == "openai":
        if not config.api_key:
            raise LLMConfigError("OPENAI_API_KEY is required when LLM_PROVIDER=openai")
        mod = load_module("langchain_openai")
        return mod.ChatOpenAI(
            model=config.model,
            api_key=config.api_key,
            temperature=config.temperature,
        )

    if config.provider == "google":
        if not config.api_key:
            raise LLMConfigError("GOOGLE_API_KEY is required when LLM_PROVIDER=google")
        mod = load_module("langchain_google_genai")
        return mod.ChatGoogleGenerativeAI(
            model=config.model,
            google_api_key=config.api_key,
            temperature=config.temperature,
        )

    if config.provider == "ollama":
        if not config.base_url:
            raise LLMConfigError("OLLAMA_BASE_URL is required when LLM_PROVIDER=ollama")
        mod = load_module("langchain_openai")
        return mod.ChatOpenAI(
            model=config.model,
            base_url=config.base_url,
            api_key=config.api_key or "ollama",
            temperature=config.temperature,
        )

    raise LLMConfigError(f"Unsupported provider: {config.provider!r}")


class LangChainModelAdapter:
    """Adapts a LangChain chat model to the ``LLMBackend`` protocol."""

    def __init__(self, chat_model: Any) -> None:
        self._chat_model = chat_model

    def generate(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[ToolDefinition],
    ) -> LLMResponse:
        model = self._chat_model
        if tools and hasattr(model, "bind_tools"):
            tool_schemas = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description or f"Invoke {tool.name}",
                        "parameters": tool.input_schema
                        or {"type": "object", "properties": {}, "additionalProperties": True},
                    },
                }
                for tool in tools
            ]
            model = model.bind_tools(tool_schemas)

        lc_messages = [(m.get("role", "user"), str(m.get("content", ""))) for m in messages]
        raw = model.invoke(lc_messages)
        content = getattr(raw, "content", "")
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text", part)) if isinstance(part, dict) else str(part)
                for part in content
            )

        parsed_calls: list[ToolCall] = []
        for idx, call in enumerate(getattr(raw, "tool_calls", None) or []):
            if isinstance(call, dict):
                parsed_calls.append(
                    ToolCall(
                        id=str(call.get("id") or f"call-{idx}"),
                        name=str(call.get("name", "")),
                        arguments=dict(call.get("args") or call.get("arguments") or {}),
                    )
                )
        return LLMResponse(content=str(content), tool_calls=tuple(parsed_calls))

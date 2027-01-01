"""Direct LLM provider factory enforcing privacy defaults (LangSmith disabled)."""

from __future__ import annotations

import importlib
import os
import re
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from .auth import ToolDefinition

_TOOL_NAME_INVALID_RE = re.compile(r"[^A-Za-z0-9_-]")
_MAX_PROVIDER_TOOL_NAME_LEN = 64
_SAFE_SCHEMA_KEYS: frozenset[str] = frozenset(
    {"type", "description", "properties", "required", "items", "enum"}
)
_NON_TEXT_PART_TYPES: frozenset[str] = frozenset(
    {"thinking", "thought", "reasoning", "tool_use", "function_call"}
)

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


def sanitize_tool_name(name: str) -> str:
    """Convert an MCP tool name (e.g. ``media.search_movies``) into a provider-safe identifier.

    Anthropic, OpenAI, and Gemini function declarations require names matching
    ``^[A-Za-z_][A-Za-z0-9_-]{0,63}$`` (dots are rejected by several providers).
    """
    replaced = _TOOL_NAME_INVALID_RE.sub("_", name.replace(".", "__"))
    if not replaced or not (replaced[0].isalpha() or replaced[0] == "_"):
        replaced = f"t_{replaced}"
    return replaced[:_MAX_PROVIDER_TOOL_NAME_LEN]


def build_tool_name_maps(
    tools: Sequence[ToolDefinition],
) -> tuple[dict[str, str], dict[str, str]]:
    """Build bijective ``(canonical -> provider_alias, provider_alias -> canonical)`` maps."""
    to_alias: dict[str, str] = {}
    from_alias: dict[str, str] = {}
    for tool in tools:
        base = sanitize_tool_name(tool.name)
        alias = base
        suffix = 2
        while alias in from_alias and from_alias[alias] != tool.name:
            tag = f"_{suffix}"
            alias = f"{base[: _MAX_PROVIDER_TOOL_NAME_LEN - len(tag)]}{tag}"
            suffix += 1
        to_alias[tool.name] = alias
        from_alias[alias] = tool.name
    return to_alias, from_alias


def _sanitize_schema_node(node: Any) -> dict[str, Any]:
    if not isinstance(node, dict):
        return {"type": "string"}
    cleaned: dict[str, Any] = {}
    for key in _SAFE_SCHEMA_KEYS:
        if key not in node:
            continue
        value = node[key]
        if key == "properties" and isinstance(value, dict):
            cleaned["properties"] = {
                str(prop_name): _sanitize_schema_node(prop_schema)
                for prop_name, prop_schema in value.items()
            }
        elif key == "items":
            cleaned["items"] = _sanitize_schema_node(value)
        elif key == "required" and isinstance(value, list):
            req = [str(item) for item in value if isinstance(item, str)]
            if req:
                cleaned["required"] = req
        elif key == "enum" and isinstance(value, list):
            cleaned["enum"] = list(value)
        elif key in {"type", "description"} and isinstance(value, str):
            cleaned[key] = value
    if "required" in cleaned and "properties" in cleaned:
        valid_props = set(cleaned["properties"])
        filtered_req = [r for r in cleaned["required"] if r in valid_props]
        if filtered_req:
            cleaned["required"] = filtered_req
        else:
            cleaned.pop("required", None)
    return cleaned


def sanitize_tool_parameters(schema: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a portable JSON Schema object safe for Gemini, Anthropic, OpenAI, and Ollama."""
    if not isinstance(schema, Mapping) or not schema:
        return {"type": "object", "properties": {}}
    cleaned = _sanitize_schema_node(dict(schema))
    cleaned.setdefault("type", "object")
    if cleaned.get("type") == "object" and not isinstance(cleaned.get("properties"), dict):
        cleaned["properties"] = {}
    return cleaned


def _extract_text_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                if part:
                    parts.append(part)
            elif isinstance(part, dict):
                part_type = str(part.get("type", "")).lower()
                if part_type in _NON_TEXT_PART_TYPES:
                    continue
                text = part.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        return "\n".join(parts)
    return str(content)


def _to_langchain_messages(
    messages: Sequence[dict[str, Any]],
    *,
    to_alias: Mapping[str, str],
    importer: Callable[[str], Any] | None = None,
) -> list[Any]:
    """Convert internal orchestrator message dicts into LangChain message objects."""
    load_module = importer or importlib.import_module
    try:
        lc_msg = load_module("langchain_core.messages")
    except ImportError:
        lc_msg = None

    def _alias(name: str) -> str:
        return to_alias.get(name, sanitize_tool_name(name)) if name else ""

    converted: list[Any] = []
    for msg in messages:
        role = str(msg.get("role", "user")).lower()
        content = "" if msg.get("content") is None else str(msg.get("content", ""))
        if lc_msg is None:
            converted.append((role, content))
            continue

        if role == "system":
            converted.append(lc_msg.SystemMessage(content=content))
        elif role == "assistant":
            raw_tool_calls = msg.get("tool_calls") or []
            if raw_tool_calls:
                lc_tool_calls = [
                    {
                        "id": str(tc.get("id") or f"call-{idx}"),
                        "name": _alias(str(tc.get("name", ""))),
                        "args": dict(tc.get("arguments") or tc.get("args") or {}),
                        "type": "tool_call",
                    }
                    for idx, tc in enumerate(raw_tool_calls)
                ]
                converted.append(lc_msg.AIMessage(content=content, tool_calls=lc_tool_calls))
            else:
                converted.append(lc_msg.AIMessage(content=content))
        elif role == "tool":
            converted.append(
                lc_msg.ToolMessage(
                    content=content,
                    tool_call_id=str(msg.get("tool_call_id") or ""),
                    name=_alias(str(msg.get("name") or "")),
                )
            )
        else:
            converted.append(lc_msg.HumanMessage(content=content))
    return converted


class LangChainModelAdapter:
    """Adapts a LangChain chat model to the ``LLMBackend`` protocol."""

    def __init__(
        self,
        chat_model: Any,
        *,
        importer: Callable[[str], Any] | None = None,
    ) -> None:
        self._chat_model = chat_model
        self._importer = importer

    def generate(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[ToolDefinition],
    ) -> LLMResponse:
        model = self._chat_model
        to_alias, from_alias = build_tool_name_maps(tools)

        if tools and hasattr(model, "bind_tools"):
            tool_schemas = [
                {
                    "type": "function",
                    "function": {
                        "name": to_alias[tool.name],
                        "description": tool.description or f"Invoke {tool.name}",
                        "parameters": sanitize_tool_parameters(tool.input_schema),
                    },
                }
                for tool in tools
            ]
            model = model.bind_tools(tool_schemas)

        lc_messages = _to_langchain_messages(
            messages,
            to_alias=to_alias,
            importer=self._importer,
        )
        raw = model.invoke(lc_messages)
        content = _extract_text_content(getattr(raw, "content", ""))

        parsed_calls: list[ToolCall] = []
        for idx, call in enumerate(getattr(raw, "tool_calls", None) or []):
            if isinstance(call, dict):
                call_id = str(call.get("id") or f"call-{idx}")
                raw_name = str(call.get("name", ""))
                raw_args = call.get("args")
                if raw_args is None:
                    raw_args = call.get("arguments")
            else:
                call_id = str(getattr(call, "id", None) or f"call-{idx}")
                raw_name = str(getattr(call, "name", "") or "")
                raw_args = getattr(call, "args", None)
                if raw_args is None:
                    raw_args = getattr(call, "arguments", None)

            args_dict = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            canonical_name = from_alias.get(raw_name, raw_name)
            parsed_calls.append(
                ToolCall(
                    id=call_id,
                    name=canonical_name,
                    arguments=args_dict,
                )
            )
        return LLMResponse(content=content, tool_calls=tuple(parsed_calls))

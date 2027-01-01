"""Runtime entrypoint for the tea-agent core assistant service."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .auth import AuthRouter
from .hitl import HITLStore
from .llm import (
    LangChainModelAdapter,
    LLMBackend,
    LLMConfig,
    create_chat_model,
    enforce_privacy_defaults,
)
from .mcp_client import HTTPTransport, MCPToolRegistry, parse_enabled_mcp_servers
from .orchestrator import AssistantOrchestrator
from .scheduler import AssistantScheduler, ScheduleConfig, load_schedules_config
from .skills import SkillLoader
from .telegram_gateway import TelegramGateway, VoiceTranscriber, build_telegram_application

logger = logging.getLogger("tea_assistant")


@dataclass
class AssistantApp:
    """Assembled core assistant runtime."""

    auth_router: AuthRouter
    hitl_store: HITLStore
    skill_loader: SkillLoader
    mcp_registry: MCPToolRegistry
    orchestrator: AssistantOrchestrator
    gateway: TelegramGateway
    scheduler: AssistantScheduler | None
    llm_config: LLMConfig


def build_app_from_env(
    env: Mapping[str, str] | None = None,
    *,
    llm_backend: LLMBackend | None = None,
    http_transport: HTTPTransport | None = None,
    voice_transcriber: VoiceTranscriber | None = None,
    discover_tools: bool = False,
    discovery_retries: int = 5,
    discovery_retry_delay: float = 1.0,
) -> AssistantApp:
    """Construct an ``AssistantApp`` from environment variables."""
    if env is None:
        enforce_privacy_defaults(os.environ)
        source: dict[str, str] = dict(os.environ)
        privacy_target: Any = os.environ
    else:
        source = dict(env)
        enforce_privacy_defaults(source)
        privacy_target = source

    users_path = Path(source.get("USERS_CONFIG_PATH", "/config/users.yaml"))
    schedules_path = Path(source.get("SCHEDULES_CONFIG_PATH", "/config/schedules.yaml"))
    skills_dir = Path(source.get("SKILLS_DIR", "/data/skills"))
    hitl_db_path = source.get("HITL_DB_PATH", "/app/state/hitl.db")

    auth_router = AuthRouter.from_yaml_file(users_path)
    hitl_store = HITLStore(hitl_db_path)
    skill_loader = SkillLoader(skills_dir)
    mcp_registry = MCPToolRegistry.from_env(source, transport=http_transport)

    if discover_tools:
        mcp_registry.discover_tools(
            ignore_unreachable=True,
            retries=discovery_retries,
            retry_delay=discovery_retry_delay,
        )

    llm_config = LLMConfig.from_env(source)
    if llm_backend is None:
        chat_model = create_chat_model(llm_config, env=privacy_target)
        llm_backend = LangChainModelAdapter(chat_model)

    orchestrator = AssistantOrchestrator(
        auth_router=auth_router,
        llm=llm_backend,
        mcp_registry=mcp_registry,
        hitl_store=hitl_store,
        skill_loader=skill_loader,
        auto_discover_tools=discover_tools,
    )
    gateway = TelegramGateway(
        auth_router=auth_router,
        orchestrator=orchestrator,
        voice_transcriber=voice_transcriber,
    )

    scheduler: AssistantScheduler | None = None
    if schedules_path.is_file():
        sched_cfg: ScheduleConfig = load_schedules_config(schedules_path)
        scheduler = AssistantScheduler(
            config=sched_cfg,
            auth_router=auth_router,
            orchestrator=orchestrator,
        )

    return AssistantApp(
        auth_router=auth_router,
        hitl_store=hitl_store,
        skill_loader=skill_loader,
        mcp_registry=mcp_registry,
        orchestrator=orchestrator,
        gateway=gateway,
        scheduler=scheduler,
        llm_config=llm_config,
    )


def _run_healthcheck(env: Mapping[str, str] | None = None) -> int:
    if env is None:
        enforce_privacy_defaults(os.environ)
        source: Mapping[str, str] = os.environ
    else:
        mutable_env = dict(env)
        enforce_privacy_defaults(mutable_env)
        source = mutable_env
    users_path = Path(source.get("USERS_CONFIG_PATH", "/config/users.yaml"))
    if users_path.is_file():
        AuthRouter.from_yaml_file(users_path)
    parse_enabled_mcp_servers(source.get("ENABLED_MCP_SERVERS"))
    LLMConfig.from_env(source)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tea-agent core assistant service")
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="Validate runtime configuration and exit 0 if healthy.",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate users.yaml, schedules.yaml, and LLM config without starting Telegram.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    enforce_privacy_defaults(os.environ)

    if args.healthcheck:
        return _run_healthcheck()

    if args.check_config:
        users_path = Path(os.environ.get("USERS_CONFIG_PATH", "/config/users.yaml"))
        AuthRouter.from_yaml_file(users_path)
        schedules_path = Path(os.environ.get("SCHEDULES_CONFIG_PATH", "/config/schedules.yaml"))
        if schedules_path.is_file():
            load_schedules_config(schedules_path)
        parse_enabled_mcp_servers(os.environ.get("ENABLED_MCP_SERVERS"))
        LLMConfig.from_env(os.environ)
        logger.info("Configuration check passed.")
        return 0

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        logger.error("TELEGRAM_BOT_TOKEN is required to run the assistant.")
        return 1

    app = build_app_from_env(discover_tools=True)
    logger.info(
        "Assistant ready (provider=%s, model=%s, mcp_servers=%s, tools=%s)",
        app.llm_config.provider,
        app.llm_config.model,
        sorted(app.mcp_registry.clients) or "(none)",
        [t.name for t in app.mcp_registry.all_tools()] or "(none)",
    )
    ap_scheduler: Any = None
    if app.scheduler is not None:
        ap_scheduler = app.scheduler.register_with_apscheduler()
        ap_scheduler.start()

    try:
        tg_app = build_telegram_application(bot_token, app.gateway)
        tg_app.run_polling()
    finally:
        if ap_scheduler is not None:
            ap_scheduler.shutdown(wait=False)
        app.hitl_store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

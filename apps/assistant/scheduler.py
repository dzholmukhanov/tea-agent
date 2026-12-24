"""APScheduler loader driven by ``config/schedules.yaml``.

Dispatches every scheduled job with ``chat_type="scheduled"`` and
``origin="scheduled_job"``, ensuring personal-scoped tools are ALWAYS stripped.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .auth import AuthRouter
from .orchestrator import AssistantOrchestrator
from .telegram_gateway import OutgoingReply

_CRON_FIELD_RE = re.compile(r"^[0-9A-Za-z*/,\-]+$")


class ScheduleConfigError(ValueError):
    """Raised when schedules.yaml is malformed or invalid."""


@dataclass(frozen=True)
class ScheduleJob:
    """Single recurring schedule entry matching config/schedules.example.yaml."""

    id: str
    enabled: bool
    cron: str
    skill: str | None
    target_chat_id: int
    prompt: str


@dataclass(frozen=True)
class ScheduleConfig:
    """Parsed schedules.yaml configuration."""

    version: int
    timezone: str
    schedules: tuple[ScheduleJob, ...]


def parse_cron_expression(cron: str) -> dict[str, str]:
    """Validate a standard 5-field cron expression and map to CronTrigger kwargs."""
    parts = cron.strip().split()
    if len(parts) != 5:
        raise ScheduleConfigError(
            f"Cron expression must have exactly 5 fields (got {len(parts)}): {cron!r}"
        )
    field_names = ("minute", "hour", "day", "month", "day_of_week")
    parsed: dict[str, str] = {}
    for name, value in zip(field_names, parts, strict=True):
        if not _CRON_FIELD_RE.match(value):
            raise ScheduleConfigError(f"Invalid cron field {name}={value!r} in {cron!r}")
        parsed[name] = value
    return parsed


def parse_schedules_dict(data: dict[str, Any]) -> ScheduleConfig:
    """Parse and validate a schedules mapping."""
    if not isinstance(data, dict):
        raise ScheduleConfigError("Schedules config must be a YAML mapping")
    version = data.get("version")
    if version != 1:
        raise ScheduleConfigError(f"Unsupported schedules config version: {version!r} (expected 1)")

    timezone = str(data.get("timezone", "UTC")).strip() or "UTC"
    raw_schedules = data.get("schedules")
    if not isinstance(raw_schedules, list):
        raise ScheduleConfigError("'schedules' must be a list")

    jobs: list[ScheduleJob] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw_schedules):
        if not isinstance(entry, dict):
            raise ScheduleConfigError(f"schedules[{idx}] must be a mapping")
        job_id = str(entry.get("id", "")).strip()
        if not job_id:
            raise ScheduleConfigError(f"schedules[{idx}] missing non-empty 'id'")
        if job_id in seen_ids:
            raise ScheduleConfigError(f"Duplicate schedule id: {job_id!r}")
        seen_ids.add(job_id)

        enabled = bool(entry.get("enabled", True))
        cron = str(entry.get("cron", "")).strip()
        parse_cron_expression(cron)

        raw_skill = entry.get("skill")
        skill = str(raw_skill).strip() if raw_skill is not None and str(raw_skill).strip() else None

        target_chat_id = entry.get("target_chat_id")
        if isinstance(target_chat_id, bool) or not isinstance(target_chat_id, int):
            raise ScheduleConfigError(
                f"schedules[{idx}].target_chat_id must be an integer, got {target_chat_id!r}"
            )

        prompt = str(entry.get("prompt", "")).strip()
        if not prompt:
            raise ScheduleConfigError(f"schedules[{idx}] missing non-empty 'prompt'")

        jobs.append(
            ScheduleJob(
                id=job_id,
                enabled=enabled,
                cron=cron,
                skill=skill,
                target_chat_id=target_chat_id,
                prompt=prompt,
            )
        )

    return ScheduleConfig(version=1, timezone=timezone, schedules=tuple(jobs))


def load_schedules_config(path: str | Path) -> ScheduleConfig:
    """Load and validate ``config/schedules.yaml`` from disk."""
    config_path = Path(path)
    if not config_path.is_file():
        raise ScheduleConfigError(f"Schedules config file not found: {config_path}")
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    return parse_schedules_dict(raw)


class AssistantScheduler:
    """Registers and dispatches scheduled jobs with shared-only execution context."""

    def __init__(
        self,
        *,
        config: ScheduleConfig,
        auth_router: AuthRouter,
        orchestrator: AssistantOrchestrator,
        notifier: Callable[[OutgoingReply], None] | None = None,
    ) -> None:
        self._config = config
        self._auth_router = auth_router
        self._orchestrator = orchestrator
        self._notifier = notifier
        self._jobs_by_id: dict[str, ScheduleJob] = {job.id: job for job in config.schedules}

    @property
    def config(self) -> ScheduleConfig:
        return self._config

    def enabled_jobs(self) -> list[ScheduleJob]:
        return [job for job in self._config.schedules if job.enabled]

    def dispatch_job(self, job_id: str) -> OutgoingReply:
        """Execute a scheduled job under ``chat_type="scheduled"`` (shared tools only)."""
        job = self._jobs_by_id.get(job_id)
        if job is None:
            raise KeyError(f"Unknown schedule job id: {job_id!r}")

        context = self._auth_router.build_scheduled_context(
            target_chat_id=job.target_chat_id,
            job_id=job.id,
        )
        state = self._orchestrator.handle_turn(
            context,
            job.prompt,
            skill_name=job.skill,
        )
        reply = OutgoingReply(
            chat_id=job.target_chat_id,
            text=state.final_response or "",
        )
        if self._notifier is not None:
            self._notifier(reply)
        return reply

    def register_with_apscheduler(self, scheduler: Any | None = None) -> Any:
        """Register all enabled jobs on an APScheduler instance."""
        if scheduler is None:
            bg_mod = importlib.import_module("apscheduler.schedulers.background")
            scheduler = bg_mod.BackgroundScheduler(timezone=self._config.timezone)

        for job in self.enabled_jobs():
            cron_kwargs = parse_cron_expression(job.cron)
            scheduler.add_job(
                self.dispatch_job,
                trigger="cron",
                args=[job.id],
                id=job.id,
                replace_existing=True,
                timezone=self._config.timezone,
                **cron_kwargs,
            )
        return scheduler

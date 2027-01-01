#!/usr/bin/env python3
"""Interactive onboarding, configuration audit, and Google OAuth helper for tea-agent.

Invoked via ``make init`` or directly with Python 3.12+ (stdlib + PyYAML only).

Security invariants enforced here (see AGENTS.md):
- ``ASSISTANT_UID`` and ``MEDIA_UID`` MUST be non-root (> 0) and distinct.
- ``LANGSMITH_TRACING=false`` and ``LANGSMITH_GATEWAY=""`` are always enforced.
- ``.env`` is written with strict ``0600`` permissions.
- Token directories ``config/tokens/{gmail,calendar}`` use ``0700`` permissions.
- Existing local configs are NEVER overwritten unless ``--force`` is passed.
- Group chats in ``config/users.yaml`` may ONLY hold ``shared`` scope (never ``personal``).
- Gmail OAuth scopes are strictly limited to ``ALLOWED_GMAIL_SCOPES``
  (``gmail.readonly``, ``gmail.modify``, ``gmail.compose`` — drafts only).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import yaml

try:
    import grp
except ImportError:  # pragma: no cover - non-POSIX platforms
    grp = None  # type: ignore[assignment]

# Hard invariant: strictly drafts-only Gmail OAuth scopes.
ALLOWED_GMAIL_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
)
ALLOWED_GMAIL_SCOPES_SET: frozenset[str] = frozenset(ALLOWED_GMAIL_SCOPES)

DEFAULT_CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar"
ALLOWED_CALENDAR_SCOPES: frozenset[str] = frozenset(
    {
        "https://www.googleapis.com/auth/calendar",
        "https://www.googleapis.com/auth/calendar.events",
        "https://www.googleapis.com/auth/calendar.readonly",
    }
)

GOOGLE_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_OAUTH_REDIRECT_URI = "http://127.0.0.1:8085/callback"
PLACEHOLDER_CLIENT_ID = "YOUR_GOOGLE_OAUTH_CLIENT_ID.apps.googleusercontent.com"
DEPLOYMENT_GUIDE_PATH = "docs/deployment.md"

SUPPORTED_LLM_PROVIDERS: tuple[str, ...] = ("anthropic", "openai", "google", "ollama")
SUPPORTED_UNTRUSTED_RUNTIMES: tuple[str, ...] = ("runc", "runsc")
VALID_TOOL_SCOPES: frozenset[str] = frozenset({"personal", "shared"})

USER_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
GMAIL_TOKEN_FILENAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_-]{0,63})_gmail\.json$")
CRON_FIELD_RE = re.compile(r"^[0-9A-Za-z*/,\-]+$")

DEFAULT_RENDER_GID = 109
DEFAULT_VIDEO_GID = 44

DATA_SUBDIR_ROLES: tuple[tuple[str, str], ...] = (
    ("skills", "assistant"),
    ("torrents", "media"),
    ("media", "media"),
    ("config", "media"),
)


@dataclass(frozen=True)
class SetupConfig:
    """Validated user configuration used to bootstrap local runtime files."""

    tz: str = "UTC"
    assistant_uid: int = 10001
    assistant_gid: int = 10001
    media_uid: int = 10002
    media_gid: int = 10002
    render_gid: int = DEFAULT_RENDER_GID
    video_gid: int = DEFAULT_VIDEO_GID
    data_dir: str = "/data"
    llm_provider: str = "anthropic"
    untrusted_runtime: str = "runc"
    user_id: str = "alice"
    telegram_user_id: int = 100000001
    group_id: int = -1000000000001
    group_name: str = "household-group"

    def validate(self) -> list[str]:
        """Validate setup choices against all security and schema invariants."""
        errors: list[str] = []
        if not self.tz.strip():
            errors.append("TZ must be a non-empty timezone string.")
        if self.assistant_uid <= 0:
            errors.append(
                f"ASSISTANT_UID must be a positive non-root integer (got {self.assistant_uid})."
            )
        if self.assistant_gid <= 0:
            errors.append(
                f"ASSISTANT_GID must be a positive non-root integer (got {self.assistant_gid})."
            )
        if self.media_uid <= 0:
            errors.append(f"MEDIA_UID must be a positive non-root integer (got {self.media_uid}).")
        if self.media_gid <= 0:
            errors.append(f"MEDIA_GID must be a positive non-root integer (got {self.media_gid}).")
        if self.render_gid <= 0:
            errors.append(
                f"RENDER_GID must be a positive non-root integer (got {self.render_gid})."
            )
        if self.video_gid <= 0:
            errors.append(f"VIDEO_GID must be a positive non-root integer (got {self.video_gid}).")
        if self.assistant_uid == self.media_uid:
            errors.append(
                f"ASSISTANT_UID and MEDIA_UID MUST be distinct (both set to {self.assistant_uid})."
            )
        if not self.data_dir.strip():
            errors.append("DATA_DIR must be a non-empty path.")
        if self.llm_provider not in SUPPORTED_LLM_PROVIDERS:
            errors.append(
                f"Unsupported LLM_PROVIDER {self.llm_provider!r} "
                f"(expected one of {', '.join(SUPPORTED_LLM_PROVIDERS)})."
            )
        if self.untrusted_runtime not in SUPPORTED_UNTRUSTED_RUNTIMES:
            errors.append(
                f"Unsupported UNTRUSTED_RUNTIME {self.untrusted_runtime!r} "
                f"(expected one of {', '.join(SUPPORTED_UNTRUSTED_RUNTIMES)})."
            )
        if not USER_ID_PATTERN.fullmatch(self.user_id):
            errors.append(
                f"Invalid user_id {self.user_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9_-]{{0,63}}$."
            )
        if self.telegram_user_id <= 0:
            errors.append(
                f"telegram_user_id must be a positive integer (got {self.telegram_user_id})."
            )
        if not self.group_name.strip():
            errors.append("group_name must be a non-empty string.")
        return errors


@dataclass
class AuditReport:
    """Aggregated findings from read-only configuration and token audits."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True)
class DataDirReport:
    """Result of inspecting host DATA_DIR subdirectories and ownership."""

    data_dir: Path
    exists: bool
    missing_subdirs: tuple[str, ...]
    ownership_mismatches: tuple[str, ...]
    guidance_commands: tuple[str, ...]


@dataclass(frozen=True)
class SkillCopyResult:
    """Outcome of copying starter skills into DATA_DIR/skills."""

    source_dir: Path
    target_dir: Path
    copied: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    source_missing: bool = False
    error: str | None = None


def detect_host_gpu_gids(
    dri_render_path: Path = Path("/dev/dri/renderD128"),
    *,
    grp_module: Any = grp,
) -> tuple[int, int]:
    """Detect numeric render/video GIDs on Linux hosts, falling back to Compose defaults."""
    render_gid = DEFAULT_RENDER_GID
    video_gid = DEFAULT_VIDEO_GID

    try:
        if dri_render_path.exists():
            gid = dri_render_path.stat().st_gid
            if gid > 0:
                render_gid = gid
    except OSError:
        pass

    if render_gid == DEFAULT_RENDER_GID and grp_module is not None:
        try:
            gid = int(grp_module.getgrnam("render").gr_gid)
            if gid > 0:
                render_gid = gid
        except (KeyError, AttributeError, ValueError):
            pass

    if grp_module is not None:
        try:
            gid = int(grp_module.getgrnam("video").gr_gid)
            if gid > 0:
                video_gid = gid
        except (KeyError, AttributeError, ValueError):
            pass

    return render_gid, video_gid


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a dotenv file."""
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def render_env_content(config: SetupConfig, template_path: Path | None = None) -> str:
    """Seed .env contents from .env.example with validated overrides and invariants."""
    overrides: dict[str, str] = {
        "TZ": config.tz,
        "ASSISTANT_UID": str(config.assistant_uid),
        "ASSISTANT_GID": str(config.assistant_gid),
        "MEDIA_UID": str(config.media_uid),
        "MEDIA_GID": str(config.media_gid),
        "RENDER_GID": str(config.render_gid),
        "VIDEO_GID": str(config.video_gid),
        "DATA_DIR": config.data_dir,
        "UNTRUSTED_RUNTIME": config.untrusted_runtime,
        "LLM_PROVIDER": config.llm_provider,
        # Hard invariants: always disabled by default
        "LANGSMITH_TRACING": "false",
        "LANGSMITH_GATEWAY": "",
    }

    if template_path is not None and template_path.is_file():
        output_lines: list[str] = []
        seen_keys: set[str] = set()
        for raw_line in template_path.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in overrides:
                    output_lines.append(f"{key}={overrides[key]}")
                    seen_keys.add(key)
                    continue
            output_lines.append(raw_line)

        missing = [k for k in overrides if k not in seen_keys]
        if missing:
            output_lines.append("")
            output_lines.append("# --- Added by scripts/setup.py ---")
            for key in missing:
                output_lines.append(f"{key}={overrides[key]}")
        return "\n".join(output_lines) + "\n"

    lines = [
        "# Generated by scripts/setup.py. Never commit .env to Git.",
        *(f"{key}={value}" for key, value in overrides.items()),
    ]
    return "\n".join(lines) + "\n"


def write_restricted_file(path: Path, content: str, mode: int = 0o600) -> None:
    """Write a file with strict permissions enforced immediately on creation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.chmod(path, mode)


def ensure_token_dirs(repo_root: Path) -> tuple[Path, Path]:
    """Create isolated token directories with strict 0700 permissions."""
    tokens_root = repo_root / "config" / "tokens"
    gmail_dir = tokens_root / "gmail"
    calendar_dir = tokens_root / "calendar"

    tokens_root.mkdir(parents=True, exist_ok=True)
    os.chmod(tokens_root, 0o700)

    for directory in (gmail_dir, calendar_dir):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)

    return gmail_dir, calendar_dir


def build_users_config_dict(config: SetupConfig) -> dict[str, Any]:
    """Build a valid AuthRouter users.yaml mapping (shared-only groups)."""
    return {
        "version": 1,
        "groups": [
            {
                "id": config.group_id,
                "name": config.group_name,
                "allowed_scopes": ["shared"],
            }
        ],
        "users": [
            {
                "id": config.user_id,
                "telegram_user_id": config.telegram_user_id,
                "role": "admin",
                "allowed_scopes": ["personal", "shared"],
                "gmail_token_path": f"/run/tokens/{config.user_id}_gmail.json",
            }
        ],
    }


def render_users_yaml(config: SetupConfig) -> str:
    """Render config/users.yaml with header comment and validated structure."""
    data = build_users_config_dict(config)
    errors = validate_users_dict(data)
    if errors:
        raise ValueError("; ".join(errors))
    header = (
        "# Generated by scripts/setup.py. NEVER commit config/users.yaml to Git.\n"
        "# Group chats MUST only allow 'shared' scope (personal tools are stripped).\n\n"
    )
    return header + yaml.safe_dump(data, sort_keys=False)


def build_schedules_config_dict(config: SetupConfig) -> dict[str, Any]:
    """Build a valid load_schedules_config schedules.yaml mapping."""
    return {
        "version": 1,
        "timezone": config.tz,
        "schedules": [
            {
                "id": "morning-weather-brief",
                "enabled": True,
                "cron": "30 6 * * 1-5",
                "skill": "morning_weather.md",
                "target_chat_id": config.group_id,
                "prompt": ("Check today's forecast and summarize clothing/gear recommendations."),
            },
            {
                "id": "weekly-curated-books",
                "enabled": False,
                "cron": "0 10 * * 0",
                "skill": "curated_bookstores.yaml",
                "target_chat_id": config.group_id,
                "prompt": "Check configured bookstores for notable new arrivals.",
            },
        ],
    }


def render_schedules_yaml(config: SetupConfig) -> str:
    """Render config/schedules.yaml with header comment and validated structure."""
    data = build_schedules_config_dict(config)
    errors = validate_schedules_dict(data)
    if errors:
        raise ValueError("; ".join(errors))
    header = "# Generated by scripts/setup.py. NEVER commit config/schedules.yaml to Git.\n\n"
    return header + yaml.safe_dump(data, sort_keys=False)


def validate_users_dict(data: Any) -> list[str]:
    """Validate a parsed users.yaml document against AuthRouter rules."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["config/users.yaml must be a YAML mapping."]

    if data.get("version") != 1:
        errors.append(
            f"config/users.yaml has unsupported version {data.get('version')!r} (expected 1)."
        )

    raw_users = data.get("users")
    if not isinstance(raw_users, list):
        errors.append("config/users.yaml field 'users' must be a list.")
        raw_users = []

    seen_user_ids: set[str] = set()
    seen_tg_ids: set[int] = set()
    for idx, entry in enumerate(raw_users):
        if not isinstance(entry, dict):
            errors.append(f"config/users.yaml users[{idx}] must be a mapping.")
            continue
        uid = str(entry.get("id", "")).strip()
        if not uid:
            errors.append(f"config/users.yaml users[{idx}] missing non-empty 'id'.")
        elif uid in seen_user_ids:
            errors.append(f"config/users.yaml duplicate user id: {uid!r}.")
        else:
            seen_user_ids.add(uid)
            if not USER_ID_PATTERN.fullmatch(uid):
                errors.append(
                    f"config/users.yaml users[{idx}] invalid id {uid!r} "
                    "(must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$)."
                )

        tg_id = entry.get("telegram_user_id")
        if isinstance(tg_id, bool) or not isinstance(tg_id, int):
            errors.append(
                f"config/users.yaml users[{idx}].telegram_user_id must be an integer "
                f"(got {tg_id!r})."
            )
        elif tg_id in seen_tg_ids:
            errors.append(f"config/users.yaml duplicate telegram_user_id: {tg_id}.")
        else:
            seen_tg_ids.add(tg_id)

        scopes = entry.get("allowed_scopes")
        if not isinstance(scopes, list) or not scopes:
            errors.append(
                f"config/users.yaml user {uid or idx!r} must define a non-empty 'allowed_scopes'."
            )
        else:
            for item in scopes:
                scope = str(item).strip()
                if scope not in VALID_TOOL_SCOPES:
                    errors.append(
                        f"config/users.yaml user {uid or idx!r} has invalid scope {scope!r}."
                    )

    raw_groups = data.get("groups")
    if raw_groups is None:
        raw_groups = []
    elif not isinstance(raw_groups, list):
        errors.append("config/users.yaml field 'groups' must be a list.")
        raw_groups = []

    seen_group_ids: set[int] = set()
    for idx, entry in enumerate(raw_groups):
        if not isinstance(entry, dict):
            errors.append(f"config/users.yaml groups[{idx}] must be a mapping.")
            continue
        gid = entry.get("id")
        if isinstance(gid, bool) or not isinstance(gid, int):
            errors.append(f"config/users.yaml groups[{idx}].id must be an integer (got {gid!r}).")
        elif gid in seen_group_ids:
            errors.append(f"config/users.yaml duplicate group id: {gid}.")
        else:
            seen_group_ids.add(gid)

        name = str(entry.get("name", "")).strip() or f"group-{gid}"
        scopes = entry.get("allowed_scopes")
        if not isinstance(scopes, list) or not scopes:
            errors.append(
                f"config/users.yaml group {name!r} must define a non-empty 'allowed_scopes'."
            )
        else:
            for item in scopes:
                scope = str(item).strip()
                if scope == "personal":
                    errors.append(
                        f"config/users.yaml group {name!r} ({gid}) MUST NOT declare "
                        "'personal' in allowed_scopes."
                    )
                elif scope not in VALID_TOOL_SCOPES:
                    errors.append(f"config/users.yaml group {name!r} has invalid scope {scope!r}.")

    return errors


def validate_schedules_dict(data: Any) -> list[str]:
    """Validate a parsed schedules.yaml document against load_schedules_config rules."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["config/schedules.yaml must be a YAML mapping."]

    if data.get("version") != 1:
        errors.append(
            f"config/schedules.yaml has unsupported version {data.get('version')!r} (expected 1)."
        )

    raw_schedules = data.get("schedules")
    if not isinstance(raw_schedules, list):
        errors.append("config/schedules.yaml field 'schedules' must be a list.")
        return errors

    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw_schedules):
        if not isinstance(entry, dict):
            errors.append(f"config/schedules.yaml schedules[{idx}] must be a mapping.")
            continue
        job_id = str(entry.get("id", "")).strip()
        if not job_id:
            errors.append(f"config/schedules.yaml schedules[{idx}] missing non-empty 'id'.")
        elif job_id in seen_ids:
            errors.append(f"config/schedules.yaml duplicate schedule id: {job_id!r}.")
        else:
            seen_ids.add(job_id)

        cron = str(entry.get("cron", "")).strip()
        parts = cron.split()
        if len(parts) != 5:
            errors.append(
                f"config/schedules.yaml schedule {job_id or idx!r} cron must have 5 fields "
                f"(got {len(parts)}): {cron!r}."
            )
        else:
            for part in parts:
                if not CRON_FIELD_RE.match(part):
                    errors.append(
                        f"config/schedules.yaml schedule {job_id or idx!r} invalid cron field "
                        f"{part!r} in {cron!r}."
                    )

        target_chat_id = entry.get("target_chat_id")
        if isinstance(target_chat_id, bool) or not isinstance(target_chat_id, int):
            errors.append(
                f"config/schedules.yaml schedules[{idx}].target_chat_id must be an integer "
                f"(got {target_chat_id!r})."
            )

        prompt = str(entry.get("prompt", "")).strip()
        if not prompt:
            errors.append(f"config/schedules.yaml schedules[{idx}] missing non-empty 'prompt'.")

    return errors


def _extract_token_scopes(data: dict[str, Any]) -> tuple[list[str] | None, str | None]:
    if "scopes" in data:
        raw = data["scopes"]
        if not isinstance(raw, list):
            return None, "field 'scopes' must be a list of strings"
        scopes: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                return None, "field 'scopes' must contain only non-empty strings"
            scopes.append(item.strip())
        return scopes, None
    if "scope" in data:
        raw = data["scope"]
        if not isinstance(raw, str):
            return None, "field 'scope' must be a space-delimited string"
        return [part for part in raw.split() if part], None
    return None, "missing explicit 'scopes' or 'scope' field"


def validate_token_file(path: Path, *, kind: str) -> list[str]:
    """Validate a single Gmail or Calendar OAuth token JSON file."""
    errors: list[str] = []
    if kind not in {"gmail", "calendar"}:
        raise ValueError(f"Unsupported token kind: {kind!r}")

    if path.is_symlink():
        return [f"{path}: symlink token files are forbidden."]
    if not path.is_file():
        return [f"{path}: token path is not a regular file."]

    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o177:
        errors.append(
            f"{path}: over-permissive file mode {oct(mode)} (expected 0o600; run chmod 600)."
        )

    expected_user_id: str | None = None
    if kind == "gmail":
        match = GMAIL_TOKEN_FILENAME_RE.fullmatch(path.name)
        if not match:
            errors.append(
                f"{path}: Gmail token filename must match '<user_id>_gmail.json' "
                "with a safe user_id."
            )
        else:
            expected_user_id = match.group(1)

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"{path}: invalid JSON ({exc}).")
        return errors

    if not isinstance(data, dict):
        errors.append(f"{path}: token JSON must be an object.")
        return errors

    if kind == "gmail" and expected_user_id is not None:
        embedded_user = data.get("user_id")
        if embedded_user is not None and embedded_user != expected_user_id:
            errors.append(
                f"{path}: token owner mismatch (filename expects {expected_user_id!r}, "
                f"JSON has {embedded_user!r})."
            )

    scopes, scope_err = _extract_token_scopes(data)
    if scope_err is not None:
        errors.append(f"{path}: {scope_err}.")
    elif not scopes:
        errors.append(f"{path}: token must declare at least one allowed {kind} OAuth scope.")
    else:
        allowed = ALLOWED_GMAIL_SCOPES_SET if kind == "gmail" else ALLOWED_CALENDAR_SCOPES
        for scope in scopes:
            if scope not in allowed:
                errors.append(
                    f"{path}: disallowed {kind} OAuth scope {scope!r} (allowed: {sorted(allowed)})."
                )

    has_cred = bool(data.get("token") or data.get("access_token") or data.get("refresh_token"))
    if not has_cred:
        errors.append(f"{path}: missing access/refresh credential fields.")

    token_uri = data.get("token_uri")
    if token_uri is not None and (
        not isinstance(token_uri, str) or not token_uri.startswith("https://")
    ):
        errors.append(f"{path}: 'token_uri' must be an https:// URL.")

    return errors


def validate_token_directories(
    repo_root: Path, *, require_dirs: bool = True
) -> tuple[list[str], list[str], list[str]]:
    """Audit config/tokens/{gmail,calendar} directory modes and JSON token files."""
    errors: list[str] = []
    warnings: list[str] = []
    info: list[str] = []

    for kind in ("gmail", "calendar"):
        token_dir = repo_root / "config" / "tokens" / kind
        if not token_dir.exists():
            msg = f"Token directory missing: {token_dir}"
            if require_dirs:
                errors.append(msg)
            else:
                warnings.append(msg)
            continue

        if token_dir.is_symlink() or not token_dir.is_dir():
            errors.append(f"Token path must be a real directory: {token_dir}")
            continue

        dir_mode = stat.S_IMODE(token_dir.stat().st_mode)
        if dir_mode & 0o077:
            errors.append(
                f"{token_dir}: over-permissive directory mode {oct(dir_mode)} "
                "(expected 0o700; run chmod 700)."
            )
        else:
            info.append(f"Token directory OK ({oct(dir_mode)}): {token_dir}")

        json_files = sorted(token_dir.glob("*.json"))
        if not json_files:
            warnings.append(f"No {kind} token JSON files found yet in {token_dir}")
            continue

        for token_file in json_files:
            file_errors = validate_token_file(token_file, kind=kind)
            if file_errors:
                errors.extend(file_errors)
            else:
                info.append(f"Valid {kind} OAuth token: {token_file.name}")

    return errors, warnings, info


def validate_env_file(env_path: Path) -> tuple[dict[str, str], list[str], list[str]]:
    """Audit .env permissions and Hard Invariants."""
    errors: list[str] = []
    info: list[str] = []

    if not env_path.is_file():
        return {}, [f"Missing environment file: {env_path}"], []

    mode = stat.S_IMODE(env_path.stat().st_mode)
    if mode & 0o177:
        errors.append(
            f"{env_path}: over-permissive file mode {oct(mode)} (expected 0o600; run chmod 600)."
        )
    else:
        info.append(f".env permissions OK ({oct(mode)}): {env_path}")

    values = parse_env_file(env_path)

    tracing = values.get("LANGSMITH_TRACING", "").strip().lower()
    if tracing != "false":
        errors.append(
            f".env invariant violation: LANGSMITH_TRACING must be 'false' "
            f"(got {values.get('LANGSMITH_TRACING')!r})."
        )

    gateway = values.get("LANGSMITH_GATEWAY", "").strip()
    if gateway:
        errors.append(
            f".env invariant violation: LANGSMITH_GATEWAY must be empty (got {gateway!r})."
        )

    parsed_uids: dict[str, int] = {}
    for uid_key in ("ASSISTANT_UID", "ASSISTANT_GID", "MEDIA_UID", "MEDIA_GID"):
        raw = values.get(uid_key, "").strip()
        try:
            num = int(raw)
        except ValueError:
            errors.append(f".env invalid {uid_key}: expected positive integer (got {raw!r}).")
            continue
        if num <= 0:
            errors.append(f".env invariant violation: {uid_key} must be non-root (> 0), got {num}.")
        else:
            parsed_uids[uid_key] = num

    if "ASSISTANT_UID" in parsed_uids and "MEDIA_UID" in parsed_uids:
        if parsed_uids["ASSISTANT_UID"] == parsed_uids["MEDIA_UID"]:
            errors.append(
                ".env invariant violation: ASSISTANT_UID and MEDIA_UID MUST be distinct "
                f"(both {parsed_uids['ASSISTANT_UID']})."
            )

    provider = values.get("LLM_PROVIDER", "").strip()
    if provider not in SUPPORTED_LLM_PROVIDERS:
        errors.append(
            f".env invalid LLM_PROVIDER {provider!r} "
            f"(expected one of {', '.join(SUPPORTED_LLM_PROVIDERS)})."
        )

    runtime = values.get("UNTRUSTED_RUNTIME", "").strip()
    if runtime not in SUPPORTED_UNTRUSTED_RUNTIMES:
        errors.append(
            f".env invalid UNTRUSTED_RUNTIME {runtime!r} "
            f"(expected one of {', '.join(SUPPORTED_UNTRUSTED_RUNTIMES)})."
        )

    return values, errors, info


def check_data_dir_layout(
    data_dir: Path,
    *,
    assistant_uid: int = 10001,
    assistant_gid: int = 10001,
    media_uid: int = 10002,
    media_gid: int = 10002,
) -> DataDirReport:
    """Inspect DATA_DIR layout and generate non-fatal chown guidance."""
    mkdir_targets = " ".join(f"{data_dir}/{name}" for name, _ in DATA_SUBDIR_ROLES)
    guidance = (
        f"sudo mkdir -p {mkdir_targets}",
        f"sudo chown -R {assistant_uid}:{assistant_gid} {data_dir}/skills",
        (
            f"sudo chown -R {media_uid}:{media_gid} "
            f"{data_dir}/torrents {data_dir}/media {data_dir}/config"
        ),
    )

    if not data_dir.exists():
        return DataDirReport(
            data_dir=data_dir,
            exists=False,
            missing_subdirs=tuple(name for name, _ in DATA_SUBDIR_ROLES),
            ownership_mismatches=(),
            guidance_commands=guidance,
        )

    missing: list[str] = []
    mismatches: list[str] = []
    for subdir_name, role in DATA_SUBDIR_ROLES:
        subdir_path = data_dir / subdir_name
        if not subdir_path.is_dir():
            missing.append(subdir_name)
            continue
        st = subdir_path.stat()
        exp_uid, exp_gid = (
            (assistant_uid, assistant_gid) if role == "assistant" else (media_uid, media_gid)
        )
        if st.st_uid != exp_uid or st.st_gid != exp_gid:
            mismatches.append(
                f"{subdir_path} is owned by {st.st_uid}:{st.st_gid} "
                f"(expected {exp_uid}:{exp_gid} for {role} stack)"
            )

    return DataDirReport(
        data_dir=data_dir,
        exists=True,
        missing_subdirs=tuple(missing),
        ownership_mismatches=tuple(mismatches),
        guidance_commands=guidance,
    )


def copy_starter_skills(
    repo_root: Path,
    data_dir: Path,
    *,
    force: bool = False,
) -> SkillCopyResult:
    """Copy generic starter skills from examples/starter-household/skills into DATA_DIR/skills."""
    source_dir = repo_root / "examples" / "starter-household" / "skills"
    target_dir = data_dir / "skills"

    if not source_dir.is_dir():
        return SkillCopyResult(
            source_dir=source_dir,
            target_dir=target_dir,
            source_missing=True,
        )

    skill_files = sorted(
        p for p in source_dir.iterdir() if p.is_file() and not p.name.startswith(".")
    )
    if not skill_files:
        return SkillCopyResult(
            source_dir=source_dir,
            target_dir=target_dir,
            source_missing=True,
        )

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return SkillCopyResult(
            source_dir=source_dir,
            target_dir=target_dir,
            error=f"Cannot create {target_dir}: {exc}",
        )

    copied: list[str] = []
    skipped: list[str] = []
    for src in skill_files:
        dst = target_dir / src.name
        if dst.exists() and not force:
            skipped.append(src.name)
            continue
        try:
            shutil.copy2(src, dst)
            copied.append(src.name)
        except OSError as exc:
            return SkillCopyResult(
                source_dir=source_dir,
                target_dir=target_dir,
                copied=tuple(copied),
                skipped=tuple(skipped),
                error=f"Failed copying {src.name} to {dst}: {exc}",
            )

    return SkillCopyResult(
        source_dir=source_dir,
        target_dir=target_dir,
        copied=tuple(copied),
        skipped=tuple(skipped),
    )


def build_gmail_consent_url(
    client_id: str = PLACEHOLDER_CLIENT_ID,
    *,
    redirect_uri: str = DEFAULT_OAUTH_REDIRECT_URI,
    state: str | None = None,
) -> str:
    """Build a Google OAuth consent URL limited strictly to ALLOWED_GMAIL_SCOPES."""
    # Defensively assert every scope belongs to ALLOWED_GMAIL_SCOPES.
    for scope in ALLOWED_GMAIL_SCOPES:
        if scope not in ALLOWED_GMAIL_SCOPES_SET:
            raise ValueError(f"Disallowed Gmail OAuth scope: {scope!r}")

    params: dict[str, str] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "access_type": "offline",
        "prompt": "consent",
        "scope": " ".join(ALLOWED_GMAIL_SCOPES),
    }
    if state:
        params["state"] = state
    return f"{GOOGLE_OAUTH_AUTH_URL}?{urlencode(params)}"


def build_calendar_consent_url(
    client_id: str = PLACEHOLDER_CLIENT_ID,
    *,
    redirect_uri: str = DEFAULT_OAUTH_REDIRECT_URI,
    scopes: Iterable[str] = (DEFAULT_CALENDAR_SCOPE,),
) -> str:
    """Build a Google OAuth consent URL for the shared household calendar."""
    validated: list[str] = []
    for scope in scopes:
        cleaned = scope.strip()
        if cleaned not in ALLOWED_CALENDAR_SCOPES:
            raise ValueError(f"Disallowed Calendar OAuth scope: {cleaned!r}")
        if cleaned not in validated:
            validated.append(cleaned)
    if not validated:
        raise ValueError("At least one allowed Calendar OAuth scope is required.")

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "access_type": "offline",
        "prompt": "consent",
        "scope": " ".join(validated),
    }
    return f"{GOOGLE_OAUTH_AUTH_URL}?{urlencode(params)}"


def _discover_user_ids(repo_root: Path) -> list[str]:
    for rel in ("config/users.yaml", "config/users.example.yaml"):
        candidate = repo_root / rel
        if not candidate.is_file():
            continue
        try:
            data = yaml.safe_load(candidate.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(data, dict) and isinstance(data.get("users"), list):
            ids = [
                str(entry.get("id", "")).strip()
                for entry in data["users"]
                if isinstance(entry, dict)
                and USER_ID_PATTERN.fullmatch(str(entry.get("id", "")).strip())
            ]
            if ids:
                return ids
    return ["alice", "bob"]


def run_oauth_helper(
    repo_root: Path,
    *,
    client_id: str = PLACEHOLDER_CLIENT_ID,
    redirect_uri: str = DEFAULT_OAUTH_REDIRECT_URI,
    output_fn: Callable[[str], None] = print,
) -> AuditReport:
    """Print Google OAuth setup instructions/URLs and validate existing token files."""
    user_ids = _discover_user_ids(repo_root)

    output_fn("=== tea-agent Google OAuth Helper ===")
    output_fn("")
    output_fn("1. Per-User Gmail OAuth (drafts only; isolated inside mcp-gmail)")
    output_fn("   Allowed Gmail scopes (strict allowlist):")
    for scope in ALLOWED_GMAIL_SCOPES:
        output_fn(f"     - {scope}")
    output_fn("")
    for uid in user_ids:
        url = build_gmail_consent_url(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=f"gmail-{uid}",
        )
        token_path = repo_root / "config" / "tokens" / "gmail" / f"{uid}_gmail.json"
        output_fn(f"   User '{uid}':")
        output_fn(f"     Consent URL : {url}")
        output_fn(f"     Save token  : {token_path}")
        output_fn(f"     Lock perms  : chmod 600 {token_path}")
        output_fn("")

    output_fn("2. Shared Household Google Calendar OAuth (isolated inside mcp-calendar)")
    output_fn(f"   Allowed Calendar scope: {DEFAULT_CALENDAR_SCOPE}")
    cal_url = build_calendar_consent_url(client_id=client_id, redirect_uri=redirect_uri)
    cal_token_path = repo_root / "config" / "tokens" / "calendar" / "calendar.json"
    output_fn(f"   Consent URL : {cal_url}")
    output_fn(f"   Save token  : {cal_token_path}")
    output_fn(f"   Lock perms  : chmod 600 {cal_token_path}")
    output_fn("")

    output_fn("3. Validating existing OAuth token files under config/tokens/{gmail,calendar}")
    errors, warnings, info = validate_token_directories(repo_root, require_dirs=False)
    for msg in info:
        output_fn(f"   [OK] {msg}")
    for msg in warnings:
        output_fn(f"   [WARN] {msg}")
    for msg in errors:
        output_fn(f"   [ERROR] {msg}")

    return AuditReport(errors=errors, warnings=warnings, info=info)


def run_check(
    repo_root: Path,
    *,
    output_fn: Callable[[str], None] = print,
) -> AuditReport:
    """Run read-only audit of .env, YAML configs, token permissions/scopes, and DATA_DIR."""
    report = AuditReport()
    env_path = repo_root / ".env"
    env_values, env_errors, env_info = validate_env_file(env_path)
    report.errors.extend(env_errors)
    report.info.extend(env_info)

    # Validate config/users.yaml
    users_path = repo_root / "config" / "users.yaml"
    allowlisted_chats: set[int] = set()
    if not users_path.is_file():
        report.errors.append(f"Missing users config: {users_path}")
    else:
        try:
            users_data = yaml.safe_load(users_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            report.errors.append(f"Failed to parse {users_path}: {exc}")
        else:
            user_errors = validate_users_dict(users_data)
            if user_errors:
                report.errors.extend(user_errors)
            else:
                report.info.append(f"Valid users config: {users_path}")
                for entry in users_data.get("users") or []:
                    allowlisted_chats.add(int(entry["telegram_user_id"]))
                for entry in users_data.get("groups") or []:
                    allowlisted_chats.add(int(entry["id"]))

    # Validate config/schedules.yaml
    schedules_path = repo_root / "config" / "schedules.yaml"
    if not schedules_path.is_file():
        report.errors.append(f"Missing schedules config: {schedules_path}")
    else:
        try:
            schedules_data = yaml.safe_load(schedules_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            report.errors.append(f"Failed to parse {schedules_path}: {exc}")
        else:
            sched_errors = validate_schedules_dict(schedules_data)
            if sched_errors:
                report.errors.extend(sched_errors)
            else:
                report.info.append(f"Valid schedules config: {schedules_path}")
                if allowlisted_chats:
                    for job in schedules_data.get("schedules") or []:
                        if job.get("enabled", True) and job["target_chat_id"] not in (
                            allowlisted_chats
                        ):
                            report.warnings.append(
                                f"Schedule {job['id']!r} targets chat {job['target_chat_id']}, "
                                "which is not allowlisted in config/users.yaml."
                            )

    # Validate token directories and token JSON files
    tok_errors, tok_warnings, tok_info = validate_token_directories(repo_root, require_dirs=True)
    report.errors.extend(tok_errors)
    report.warnings.extend(tok_warnings)
    report.info.extend(tok_info)

    # Non-fatal DATA_DIR layout & ownership guidance
    data_dir = Path(env_values.get("DATA_DIR") or "/data")
    assistant_uid = _safe_int(env_values.get("ASSISTANT_UID"), 10001)
    assistant_gid = _safe_int(env_values.get("ASSISTANT_GID"), assistant_uid)
    media_uid = _safe_int(env_values.get("MEDIA_UID"), 10002)
    media_gid = _safe_int(env_values.get("MEDIA_GID"), media_uid)

    data_report = check_data_dir_layout(
        data_dir,
        assistant_uid=assistant_uid,
        assistant_gid=assistant_gid,
        media_uid=media_uid,
        media_gid=media_gid,
    )
    _append_data_dir_messages(data_report, report)

    output_fn("=== tea-agent Configuration Audit (--check) ===")
    for msg in report.info:
        output_fn(f"[OK] {msg}")
    for msg in report.warnings:
        output_fn(f"[WARN] {msg}")
    for msg in report.errors:
        output_fn(f"[ERROR] {msg}")
    output_fn(f"Summary: {len(report.errors)} error(s), {len(report.warnings)} warning(s).")
    return report


def _safe_int(raw: str | None, fallback: int) -> int:
    if raw is None:
        return fallback
    try:
        val = int(raw.strip())
    except ValueError:
        return fallback
    return val if val > 0 else fallback


def _append_data_dir_messages(data_report: DataDirReport, report: AuditReport) -> None:
    if not data_report.exists:
        report.warnings.append(
            f"DATA_DIR {data_report.data_dir} does not exist yet on this host "
            "(non-fatal on a dev workstation). Create and set ownership before deployment:"
        )
        for cmd in data_report.guidance_commands:
            report.warnings.append(f"  {cmd}")
        return

    if data_report.missing_subdirs:
        missing_str = ", ".join(data_report.missing_subdirs)
        report.warnings.append(
            f"DATA_DIR {data_report.data_dir} is missing subdirectories: {missing_str}."
        )
    if data_report.ownership_mismatches:
        for mismatch in data_report.ownership_mismatches:
            report.warnings.append(f"DATA_DIR ownership mismatch: {mismatch}")
    if data_report.missing_subdirs or data_report.ownership_mismatches:
        report.warnings.append("Recommended host storage setup commands:")
        for cmd in data_report.guidance_commands:
            report.warnings.append(f"  {cmd}")
    else:
        report.info.append(f"DATA_DIR layout and ownership OK: {data_report.data_dir}")


def _prompt_text(
    label: str,
    default: str,
    *,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
    hint: str | None = None,
    validator: Callable[[str], str | None] | None = None,
) -> str:
    if hint:
        for line in hint.splitlines():
            output_fn(f"  {line}")
    while True:
        raw = input_fn(f"{label} [{default}]: ").strip()
        value = raw if raw else default
        if validator is None:
            output_fn("")
            return value
        err = validator(value)
        if err is None:
            output_fn("")
            return value
        output_fn(f"  Invalid input: {err}")


def _prompt_int(
    label: str,
    default: int,
    *,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
    hint: str | None = None,
    validator: Callable[[int], str | None] | None = None,
) -> int:
    if hint:
        for line in hint.splitlines():
            output_fn(f"  {line}")
    while True:
        raw = input_fn(f"{label} [{default}]: ").strip()
        if not raw:
            value = default
        else:
            try:
                value = int(raw)
            except ValueError:
                output_fn(f"  Invalid input: expected an integer (got {raw!r}).")
                continue
        if validator is None:
            output_fn("")
            return value
        err = validator(value)
        if err is None:
            output_fn("")
            return value
        output_fn(f"  Invalid input: {err}")


def prompt_interactive_config(
    defaults: SetupConfig,
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> SetupConfig:
    """Collect onboarding choices interactively with invariant validation."""
    output_fn("=== tea-agent Interactive Setup ===")
    output_fn("Press Enter to accept the default value in [brackets].")
    output_fn("All generated configs stay local and gitignored.\n")

    output_fn("--- 1. Host & Container Isolation ---")
    tz = _prompt_text(
        "Timezone (TZ)",
        defaults.tz,
        hint=(
            "IANA timezone for schedules, calendar events, and logs "
            "(e.g. America/New_York, Europe/Berlin)."
        ),
        input_fn=input_fn,
        output_fn=output_fn,
        validator=lambda v: None if v.strip() else "timezone cannot be empty",
    )
    assistant_uid = _prompt_int(
        "Assistant UID",
        defaults.assistant_uid,
        hint=(
            "Non-root numeric Linux User ID for Assistant containers "
            "(owns /data/skills; leave default unless already in use)."
        ),
        input_fn=input_fn,
        output_fn=output_fn,
        validator=lambda v: None if v > 0 else "UID must be a positive non-root integer",
    )
    media_default = defaults.media_uid if defaults.media_uid != assistant_uid else assistant_uid + 1
    media_uid = _prompt_int(
        "Media UID",
        media_default,
        hint=(
            "Separate non-root numeric Linux User ID for Media containers "
            "(owns /data/media and /data/torrents; must differ from Assistant UID)."
        ),
        input_fn=input_fn,
        output_fn=output_fn,
        validator=lambda v: (
            "UID must be a positive non-root integer"
            if v <= 0
            else (
                f"MEDIA_UID must differ from ASSISTANT_UID ({assistant_uid})"
                if v == assistant_uid
                else None
            )
        ),
    )
    data_dir = _prompt_text(
        "Host data directory (DATA_DIR)",
        defaults.data_dir,
        hint=(
            "Host path storing skills, media, torrents, and service configs "
            "(ideally a dedicated disk/LVM volume)."
        ),
        input_fn=input_fn,
        output_fn=output_fn,
        validator=lambda v: None if v.strip() else "DATA_DIR cannot be empty",
    )

    output_fn("--- 2. AI & Sandbox Runtime ---")
    llm_provider = _prompt_text(
        "LLM provider",
        defaults.llm_provider,
        hint=(
            "Direct LLM provider SDK to use (LangSmith tracing stays disabled by default).\n"
            f"Options: {' | '.join(SUPPORTED_LLM_PROVIDERS)}"
        ),
        input_fn=input_fn,
        output_fn=output_fn,
        validator=lambda v: (
            None
            if v in SUPPORTED_LLM_PROVIDERS
            else f"choose one of {', '.join(SUPPORTED_LLM_PROVIDERS)}"
        ),
    )
    untrusted_runtime = _prompt_text(
        "Untrusted sandbox runtime",
        defaults.untrusted_runtime,
        hint=(
            "Docker runtime for untrusted sandboxes (qbittorrent, pdf-parser, cart-worker).\n"
            "Use 'runc' for standard Docker, or 'runsc' only if gVisor is installed on this host."
        ),
        input_fn=input_fn,
        output_fn=output_fn,
        validator=lambda v: (
            None
            if v in SUPPORTED_UNTRUSTED_RUNTIMES
            else f"choose one of {', '.join(SUPPORTED_UNTRUSTED_RUNTIMES)}"
        ),
    )

    output_fn("--- 3. Telegram Access & Household Group ---")
    user_id = _prompt_text(
        "Primary admin user ID",
        defaults.user_id,
        hint=(
            "Short handle for the primary admin (names your Gmail token file <id>_gmail.json; "
            "letters, digits, '_' or '-')."
        ),
        input_fn=input_fn,
        output_fn=output_fn,
        validator=lambda v: (
            None if USER_ID_PATTERN.fullmatch(v) else "must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
        ),
    )
    telegram_user_id = _prompt_int(
        "Primary admin Telegram user ID",
        defaults.telegram_user_id,
        hint=(
            "Your numeric Telegram user ID (message @userinfobot in Telegram, or press Enter\n"
            "to keep a placeholder and edit config/users.yaml later)."
        ),
        input_fn=input_fn,
        output_fn=output_fn,
        validator=lambda v: None if v > 0 else "Telegram user ID must be a positive integer",
    )
    group_id = _prompt_int(
        "Shared household Telegram group ID",
        defaults.group_id,
        hint=(
            "Negative numeric ID of your shared household Telegram group (e.g. -1001234567890).\n"
            "Press Enter to keep a placeholder and update config/users.yaml later."
        ),
        input_fn=input_fn,
        output_fn=output_fn,
    )
    group_name = _prompt_text(
        "Shared household group name",
        defaults.group_name,
        hint="Friendly display name for your shared household group in config/users.yaml.",
        input_fn=input_fn,
        output_fn=output_fn,
        validator=lambda v: None if v.strip() else "group name cannot be empty",
    )

    return SetupConfig(
        tz=tz,
        assistant_uid=assistant_uid,
        assistant_gid=assistant_uid,
        media_uid=media_uid,
        media_gid=media_uid,
        render_gid=defaults.render_gid,
        video_gid=defaults.video_gid,
        data_dir=data_dir,
        llm_provider=llm_provider,
        untrusted_runtime=untrusted_runtime,
        user_id=user_id,
        telegram_user_id=telegram_user_id,
        group_id=group_id,
        group_name=group_name,
    )


def _write_or_skip(
    path: Path,
    content: str,
    *,
    force: bool,
    mode: int | None,
    output_fn: Callable[[str], None],
) -> bool:
    """Write a generated local config file unless it exists and force is False."""
    if path.exists() and not force:
        output_fn(f"[SKIP] {path} already exists (pass --force to overwrite).")
        return False

    if mode is not None:
        write_restricted_file(path, content, mode=mode)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    perm_note = f" (mode {oct(mode)})" if mode is not None else ""
    output_fn(f"[WRITE] {path}{perm_note}")
    return True


def run_setup(
    repo_root: Path,
    config: SetupConfig,
    *,
    force: bool = False,
    do_copy_starter_skills: bool = False,
    output_fn: Callable[[str], None] = print,
) -> int:
    """Generate .env, config YAMLs, isolated token dirs, and check DATA_DIR."""
    errors = config.validate()
    if errors:
        for err in errors:
            output_fn(f"[ERROR] {err}")
        return 1

    env_path = repo_root / ".env"
    env_template = repo_root / ".env.example"
    users_path = repo_root / "config" / "users.yaml"
    schedules_path = repo_root / "config" / "schedules.yaml"

    env_content = render_env_content(config, env_template if env_template.is_file() else None)
    users_content = render_users_yaml(config)
    schedules_content = render_schedules_yaml(config)

    _write_or_skip(env_path, env_content, force=force, mode=0o600, output_fn=output_fn)
    _write_or_skip(users_path, users_content, force=force, mode=None, output_fn=output_fn)
    _write_or_skip(schedules_path, schedules_content, force=force, mode=None, output_fn=output_fn)

    gmail_dir, calendar_dir = ensure_token_dirs(repo_root)
    output_fn(f"[OK] Isolated token directories ready (mode 0o700): {gmail_dir}, {calendar_dir}")

    if do_copy_starter_skills:
        copy_result = copy_starter_skills(repo_root, Path(config.data_dir), force=force)
        if copy_result.error:
            output_fn(f"[WARN] Starter skills copy skipped: {copy_result.error}")
        elif copy_result.source_missing:
            output_fn(
                f"[INFO] No starter skills found at {copy_result.source_dir} (nothing copied)."
            )
        else:
            output_fn(
                f"[OK] Starter skills in {copy_result.target_dir}: "
                f"copied={list(copy_result.copied)}, skipped={list(copy_result.skipped)}"
            )

    data_report = check_data_dir_layout(
        Path(config.data_dir),
        assistant_uid=config.assistant_uid,
        assistant_gid=config.assistant_gid,
        media_uid=config.media_uid,
        media_gid=config.media_gid,
    )
    audit = AuditReport()
    _append_data_dir_messages(data_report, audit)
    for msg in audit.info:
        output_fn(f"[OK] {msg}")
    for msg in audit.warnings:
        output_fn(f"[INFO] {msg}")

    output_fn("")
    output_fn("Next steps:")
    output_fn("  1. Fill API keys / TELEGRAM_BOT_TOKEN in .env")
    output_fn("  2. Run: make oauth && make check")
    output_fn(f"  3. Continue with {DEPLOYMENT_GUIDE_PATH} (Steps 5-7) to launch the stacks")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Interactive onboarding, configuration audit, and OAuth helper for tea-agent."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=default_root,
        help="Repository root directory (defaults to the tea-agent repo root).",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Use defaults and CLI flags without prompting on stdin.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing .env, config/users.yaml, config/schedules.yaml, and skills.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only audit of .env, config YAMLs, token dirs/scopes, and DATA_DIR layout.",
    )
    parser.add_argument(
        "--oauth-helper",
        action="store_true",
        help="Print Google OAuth consent URLs/instructions and audit existing token JSON files.",
    )
    parser.add_argument(
        "--copy-starter-skills",
        action="store_true",
        help="Copy starter skills from examples/starter-household/skills/ into DATA_DIR/skills.",
    )

    # Configuration override flags
    parser.add_argument("--tz", default="UTC", help="Timezone for TZ and schedules (default: UTC).")
    parser.add_argument(
        "--assistant-uid",
        type=int,
        default=10001,
        help="Non-root UID for the assistant stack (default: 10001).",
    )
    parser.add_argument(
        "--assistant-gid",
        type=int,
        default=None,
        help="Non-root GID for the assistant stack (defaults to --assistant-uid).",
    )
    parser.add_argument(
        "--media-uid",
        type=int,
        default=10002,
        help="Non-root UID for the media stack, distinct from assistant UID (default: 10002).",
    )
    parser.add_argument(
        "--media-gid",
        type=int,
        default=None,
        help="Non-root GID for the media stack (defaults to --media-uid).",
    )
    parser.add_argument(
        "--render-gid",
        type=int,
        default=None,
        help=(
            "Numeric host 'render' GID for Intel Quick Sync "
            f"(auto-detected on Linux; fallback: {DEFAULT_RENDER_GID})."
        ),
    )
    parser.add_argument(
        "--video-gid",
        type=int,
        default=None,
        help=(
            "Numeric host 'video' GID for Intel Quick Sync "
            f"(auto-detected on Linux; fallback: {DEFAULT_VIDEO_GID})."
        ),
    )
    parser.add_argument(
        "--data-dir",
        default="/data",
        help="Host DATA_DIR root path (default: /data).",
    )
    parser.add_argument(
        "--llm-provider",
        default="anthropic",
        help=f"LLM provider ({', '.join(SUPPORTED_LLM_PROVIDERS)}; default: anthropic).",
    )
    parser.add_argument(
        "--untrusted-runtime",
        default="runc",
        help=(
            f"Untrusted container runtime ({', '.join(SUPPORTED_UNTRUSTED_RUNTIMES)}; "
            "default: runc)."
        ),
    )
    parser.add_argument(
        "--user-id",
        default="alice",
        help="Primary admin user_id in config/users.yaml (default: alice).",
    )
    parser.add_argument(
        "--telegram-user-id",
        type=int,
        default=100000001,
        help="Primary admin Telegram user ID (default: 100000001).",
    )
    parser.add_argument(
        "--group-id",
        type=int,
        default=-1000000000001,
        help="Allowlisted shared household Telegram group ID (default: -1000000000001).",
    )
    parser.add_argument(
        "--group-name",
        default="household-group",
        help="Allowlisted shared household group name (default: household-group).",
    )
    parser.add_argument(
        "--client-id",
        default=PLACEHOLDER_CLIENT_ID,
        help="Google OAuth Client ID for --oauth-helper consent URLs.",
    )
    parser.add_argument(
        "--redirect-uri",
        default=DEFAULT_OAUTH_REDIRECT_URI,
        help="OAuth redirect URI for --oauth-helper consent URLs.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()

    if args.check:
        report = run_check(repo_root, output_fn=output_fn)
        return 0 if report.ok else 1

    if args.oauth_helper:
        report = run_oauth_helper(
            repo_root,
            client_id=args.client_id,
            redirect_uri=args.redirect_uri,
            output_fn=output_fn,
        )
        return 0 if report.ok else 1

    assistant_gid = args.assistant_gid if args.assistant_gid is not None else args.assistant_uid
    media_gid = args.media_gid if args.media_gid is not None else args.media_uid
    detected_render_gid, detected_video_gid = detect_host_gpu_gids()
    render_gid = args.render_gid if args.render_gid is not None else detected_render_gid
    video_gid = args.video_gid if args.video_gid is not None else detected_video_gid

    defaults = SetupConfig(
        tz=args.tz,
        assistant_uid=args.assistant_uid,
        assistant_gid=assistant_gid,
        media_uid=args.media_uid,
        media_gid=media_gid,
        render_gid=render_gid,
        video_gid=video_gid,
        data_dir=args.data_dir,
        llm_provider=args.llm_provider,
        untrusted_runtime=args.untrusted_runtime,
        user_id=args.user_id,
        telegram_user_id=args.telegram_user_id,
        group_id=args.group_id,
        group_name=args.group_name,
    )

    if args.non_interactive:
        config = defaults
    else:
        config = prompt_interactive_config(defaults, input_fn=input_fn, output_fn=output_fn)

    return run_setup(
        repo_root,
        config,
        force=args.force,
        do_copy_starter_skills=args.copy_starter_skills,
        output_fn=output_fn,
    )


if __name__ == "__main__":
    sys.exit(main())

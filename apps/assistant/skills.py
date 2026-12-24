"""Safe Living Skills loader reading exclusively from ``/data/skills``."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ALLOWED_SKILL_EXTENSIONS: frozenset[str] = frozenset({".md", ".txt", ".yaml", ".yml"})


class SkillPathError(ValueError):
    """Raised when a requested skill path attempts traversal or is invalid."""


class SkillNotFoundError(FileNotFoundError):
    """Raised when a valid skill path does not exist."""


@dataclass(frozen=True)
class SkillDocument:
    """Loaded Living Skill document."""

    name: str
    relative_path: str
    content: str
    parsed_yaml: Any = None


class SkillLoader:
    """Path-traversal-guarded loader for household Living Skills."""

    def __init__(
        self,
        root_dir: str | Path = "/data/skills",
        *,
        max_file_bytes: int = 256 * 1024,
    ) -> None:
        self._root = Path(root_dir).resolve()
        self._max_file_bytes = max_file_bytes

    @property
    def root_dir(self) -> Path:
        return self._root

    def resolve_path(self, relative_path: str) -> Path:
        """Resolve ``relative_path`` strictly inside ``self.root_dir``.

        Rejects empty paths, NUL bytes, absolute paths, parent-directory
        traversal (``..``), disallowed extensions, and symlinks pointing
        outside ``self.root_dir``.
        """
        raw = str(relative_path).strip()
        if not raw or "\x00" in raw:
            raise SkillPathError("Skill path must be a non-empty relative path without NUL bytes")
        if "\\" in raw:
            raise SkillPathError(f"Backslashes are not allowed in skill path: {raw!r}")

        rel = Path(raw)
        if rel.is_absolute():
            raise SkillPathError(f"Absolute skill paths are forbidden: {raw!r}")
        if any(part in {"..", ""} for part in rel.parts):
            raise SkillPathError(f"Path traversal segment forbidden in skill path: {raw!r}")
        if rel.suffix.lower() not in ALLOWED_SKILL_EXTENSIONS:
            raise SkillPathError(
                f"Unsupported skill file extension {rel.suffix!r} for {raw!r}; "
                f"allowed: {sorted(ALLOWED_SKILL_EXTENSIONS)}"
            )

        candidate = (self._root / rel).resolve()
        try:
            candidate.relative_to(self._root)
        except ValueError as exc:
            raise SkillPathError(
                f"Resolved skill path escapes skills root directory: {raw!r}"
            ) from exc
        return candidate

    def load_skill(self, relative_path: str) -> SkillDocument:
        """Read and validate a Living Skill document from ``self.root_dir``."""
        resolved = self.resolve_path(relative_path)
        if not resolved.is_file():
            raise SkillNotFoundError(f"Skill file not found: {relative_path}")

        size = resolved.stat().st_size
        if size > self._max_file_bytes:
            raise SkillPathError(
                f"Skill file {relative_path!r} exceeds maximum size "
                f"({size} > {self._max_file_bytes})"
            )

        content = resolved.read_text(encoding="utf-8")
        parsed_yaml: Any = None
        if resolved.suffix.lower() in {".yaml", ".yml"}:
            parsed_yaml = yaml.safe_load(content)

        rel_posix = resolved.relative_to(self._root).as_posix()
        return SkillDocument(
            name=resolved.stem,
            relative_path=rel_posix,
            content=content,
            parsed_yaml=parsed_yaml,
        )

    def list_skills(self) -> list[str]:
        """List all valid skill files under ``self.root_dir``."""
        if not self._root.is_dir():
            return []
        found: list[str] = []
        for path in sorted(self._root.rglob("*")):
            if not path.is_file():
                continue
            if any(part.startswith(".") for part in path.relative_to(self._root).parts):
                continue
            if path.suffix.lower() not in ALLOWED_SKILL_EXTENSIONS:
                continue
            try:
                resolved = path.resolve()
                rel = resolved.relative_to(self._root).as_posix()
            except ValueError:
                continue
            found.append(rel)
        return found

"""Automated security and architecture invariant tests for tea-agent.

These tests enforce the Hard Invariants documented in AGENTS.md across all
Docker Compose files, repository configuration templates, and tracked files.
"""

from __future__ import annotations

import copy
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

# Files allowed to mention forbidden terms like `gmail.send` or `docker.sock`
# because they define policy, documentation, or the tests themselves.
POLICY_ALLOWLIST = {
    "AGENTS.md",
    "ROADMAP.md",
    ".gitleaks.toml",
    "docs/contracts/mcp-tools.md",
    "tests/test_invariants.py",
    "docker-compose.yml",  # comments only; compose structure validated structurally below
    "stacks/media/compose.yml",
}

MEDIA_BRIDGE_ALLOWED_SERVICES = {"mcp-media", "seerr"}
UNTRUSTED_SERVICES = {"cart-worker", "pdf-parser", "qbittorrent"}
ASSISTANT_SERVICES = {
    "assistant",
    "mcp-gmail",
    "mcp-calendar",
    "mcp-weather",
    "mcp-media",
    "pdf-parser",
    "cart-worker",
}


def find_compose_files(root: Path = REPO_ROOT) -> list[Path]:
    patterns = [
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.*.yml",
        "compose.*.yaml",
        "stacks/**/compose*.yml",
        "stacks/**/compose*.yaml",
        "apps/**/compose*.yml",
        "apps/**/compose*.yaml",
    ]
    found: set[Path] = set()
    for pattern in patterns:
        found.update(root.glob(pattern))
    return sorted(found)


def _normalize_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, dict):
        return [str(k) for k in value]
    return []


def _normalize_env_map(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {str(k): "" if v is None else str(v) for k, v in value.items()}
    if isinstance(value, list):
        env_map: dict[str, str] = {}
        for item in value:
            text = str(item)
            if "=" in text:
                k, v = text.split("=", 1)
                env_map[k] = v
            else:
                env_map[text] = ""
        return env_map
    return {}


def _is_root_id(raw: str) -> bool:
    val = raw.strip()
    return not val or val in {"0", "0:0", "root", "root:root"} or val.startswith("0:")


def _extract_volume_sources_and_targets(volumes: Any) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if not isinstance(volumes, list):
        return pairs
    for entry in volumes:
        if isinstance(entry, str):
            parts = entry.split(":")
            src = parts[0] if len(parts) >= 1 else ""
            dst = parts[1] if len(parts) >= 2 else ""
            pairs.append((src, dst))
        elif isinstance(entry, dict):
            pairs.append((str(entry.get("source", "")), str(entry.get("target", ""))))
    return pairs


def validate_compose_document(doc: dict[str, Any], *, is_root: bool = False) -> list[str]:
    """Validate a parsed Docker Compose document against AGENTS.md Hard Invariants.

    Returns a list of violation strings (empty means compliant).
    """
    violations: list[str] = []
    networks = doc.get("networks") or {}
    services = doc.get("services") or {}

    if is_root:
        for req_net in ("assistant_internal", "media_bridge"):
            if req_net not in networks:
                violations.append(f"Root compose missing required network '{req_net}'")

    for net_name in ("assistant_internal", "media_bridge"):
        if net_name in networks:
            net_cfg = networks.get(net_name) or {}
            if not net_cfg.get("external") and net_cfg.get("internal") is not True:
                violations.append(f"Network '{net_name}' MUST set internal: true")

    if not isinstance(services, dict):
        violations.append("'services' must be a mapping")
        return violations

    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            violations.append(f"Service '{svc_name}' definition must be a mapping")
            continue

        # 1. No privileged mode
        if svc.get("privileged") is True:
            violations.append(f"Service '{svc_name}' MUST NOT set privileged: true")

        # 2. No docker.sock mount
        for src, dst in _extract_volume_sources_and_targets(svc.get("volumes")):
            if "docker.sock" in src or "docker.sock" in dst:
                violations.append(f"Service '{svc_name}' MUST NOT mount docker.sock ({src}:{dst})")

            # Assistant stack must not mount media /data (except /data/skills)
            if svc_name in ASSISTANT_SERVICES:
                for path in (src, dst):
                    norm = path.rstrip("/")
                    if norm == "/data" or (
                        norm.startswith("/data/") and not norm.startswith("/data/skills")
                    ):
                        violations.append(
                            f"Assistant service '{svc_name}' MUST NOT mount media path '{path}'"
                        )

        # 3. Hardening: cap_drop: [ALL], no-new-privileges:true, non-root user
        raw_cap_drop = _normalize_list(svc.get("cap_drop"))
        if len(raw_cap_drop) != len(set(raw_cap_drop)):
            violations.append(f"Service '{svc_name}' MUST NOT have duplicate cap_drop entries")
        cap_drop = {c.upper() for c in raw_cap_drop}
        if "ALL" not in cap_drop:
            violations.append(f"Service '{svc_name}' MUST include cap_drop: [ALL]")

        sec_opts = _normalize_list(svc.get("security_opt"))
        if len(sec_opts) != len(set(sec_opts)):
            violations.append(f"Service '{svc_name}' MUST NOT have duplicate security_opt entries")
        if "no-new-privileges:true" not in sec_opts:
            violations.append(
                f"Service '{svc_name}' MUST include security_opt: [no-new-privileges:true]"
            )

        user = str(svc.get("user", "")).strip()
        if svc_name == "gluetun" and not user:
            # Sole documented exception (AGENTS.md): gluetun needs container init root
            # with ONLY NET_ADMIN to write /etc/resolv.conf, create the tunnel, and set iptables.
            cap_add = {c.upper() for c in _normalize_list(svc.get("cap_add"))}
            if cap_add != {"NET_ADMIN"}:
                violations.append(
                    f"Service 'gluetun' running without non-root user MUST set "
                    f"cap_add: [NET_ADMIN] only (got {sorted(cap_add)!r})"
                )
            env_map = _normalize_env_map(svc.get("environment"))
            if _is_root_id(env_map.get("PUID", "")) or _is_root_id(env_map.get("PGID", "")):
                violations.append(
                    "Service 'gluetun' running without non-root user MUST set non-root PUID/PGID"
                )
        elif _is_root_id(user):
            violations.append(f"Service '{svc_name}' MUST specify a non-root user (got {user!r})")

        # 4. Network isolation rules
        svc_networks = set(_normalize_list(svc.get("networks")))
        if "media_bridge" in svc_networks and svc_name not in MEDIA_BRIDGE_ALLOWED_SERVICES:
            violations.append(
                f"Service '{svc_name}' MUST NOT attach to 'media_bridge' "
                f"(allowed: {sorted(MEDIA_BRIDGE_ALLOWED_SERVICES)})"
            )

        if svc_name == "pdf-parser" and svc.get("network_mode") != "none":
            violations.append("Service 'pdf-parser' MUST set network_mode: none")

        if svc_name == "qbittorrent" and svc.get("network_mode") != "service:gluetun":
            violations.append("Service 'qbittorrent' MUST set network_mode: service:gluetun")

        # 5. Untrusted runtime support (optional gVisor)
        if svc_name in UNTRUSTED_SERVICES:
            runtime = str(svc.get("runtime", "")).strip()
            if "UNTRUSTED_RUNTIME" not in runtime and runtime != "runsc":
                violations.append(
                    f"Untrusted service '{svc_name}' MUST set runtime using "
                    f"UNTRUSTED_RUNTIME or runsc (got {runtime!r})"
                )

    return violations


def _is_override_compose_file(path: Path, root: Path = REPO_ROOT) -> bool:
    rel = path.resolve().relative_to(root.resolve()).as_posix()
    return "/" not in rel and rel.startswith("compose.")


def _merge_compose_override(
    base_services: dict[str, dict[str, Any]],
    override_doc: dict[str, Any],
) -> dict[str, Any]:
    """Merge an override compose file onto base services using Compose list-concatenation rules."""
    merged_services: dict[str, Any] = {}
    for svc_name, override_svc in (override_doc.get("services") or {}).items():
        merged = copy.deepcopy(base_services.get(svc_name, {}))
        if isinstance(override_svc, dict):
            for key, value in override_svc.items():
                if isinstance(value, list) and isinstance(merged.get(key), list):
                    merged[key] = [*merged[key], *value]
                elif isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                else:
                    merged[key] = copy.deepcopy(value)
        merged_services[svc_name] = merged
    return {"services": merged_services}


class TestRepoInvariants(unittest.TestCase):
    """Live checks against all files currently in the repository."""

    def test_compose_files_satisfy_invariants(self) -> None:
        compose_files = find_compose_files()
        self.assertTrue(compose_files, "Expected at least root docker-compose.yml")

        base_files = [p for p in compose_files if not _is_override_compose_file(p)]
        override_files = [p for p in compose_files if _is_override_compose_file(p)]

        base_services: dict[str, dict[str, Any]] = {}
        for path in base_files:
            with self.subTest(compose_file=str(path.relative_to(REPO_ROOT))):
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertIsInstance(doc, dict, f"{path} did not parse as a YAML mapping")
                is_root = path.resolve() == (REPO_ROOT / "docker-compose.yml").resolve()
                violations = validate_compose_document(doc, is_root=is_root)
                self.assertEqual(violations, [], f"Invariant violations in {path}: {violations}")
                for svc_name, svc_cfg in (doc.get("services") or {}).items():
                    if isinstance(svc_cfg, dict):
                        base_services[svc_name] = svc_cfg

        for path in override_files:
            with self.subTest(compose_override=str(path.relative_to(REPO_ROOT))):
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertIsInstance(doc, dict, f"{path} did not parse as a YAML mapping")
                merged = _merge_compose_override(base_services, doc)
                violations = validate_compose_document(merged, is_root=False)
                self.assertEqual(
                    violations,
                    [],
                    f"Invariant violations after merging override {path}: {violations}",
                )

    def test_no_forbidden_gmail_send_or_docker_sock_in_code(self) -> None:
        for path in sorted(REPO_ROOT.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            if (
                rel.startswith(".git/")
                or rel.startswith(".venv/")
                or rel.startswith(".worktrees/")
                or rel in POLICY_ALLOWLIST
            ):
                continue
            if rel.endswith("tea_agent_specification.md"):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue

            self.assertNotIn(
                "gmail.send",
                text,
                f"Forbidden OAuth scope 'gmail.send' found in {rel}",
            )
            self.assertNotIn(
                "docker.sock",
                text,
                f"Forbidden 'docker.sock' reference found in {rel}",
            )

    def test_env_example_disables_langsmith_by_default(self) -> None:
        env_example = REPO_ROOT / ".env.example"
        self.assertTrue(env_example.exists(), ".env.example must exist")
        lines = {
            line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip()
            for line in env_example.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#") and "=" in line
        }
        self.assertEqual(lines.get("LANGSMITH_TRACING"), "false")
        self.assertEqual(lines.get("LANGSMITH_GATEWAY"), "")
        self.assertNotEqual(lines.get("ASSISTANT_UID"), lines.get("MEDIA_UID"))

    def test_gitignore_covers_sensitive_paths(self) -> None:
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        required_patterns = [
            ".env",
            "config/users.yaml",
            "config/schedules.yaml",
            "tea_agent_specification.md",
            "**/user_data_dir/",
            "data/",
        ]
        for pattern in required_patterns:
            self.assertIn(pattern, gitignore, f".gitignore missing required entry: {pattern}")

    def test_no_sensitive_files_tracked_in_git(self) -> None:
        git_bin = shutil.which("git")
        self.assertIsNotNone(git_bin, "git executable must be available")
        proc = subprocess.run(  # noqa: S603
            [str(git_bin), "ls-files"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        tracked = proc.stdout.splitlines()
        forbidden_exact = {
            ".env",
            "config/users.yaml",
            "config/schedules.yaml",
            "specs/tea_agent_specification.md",
        }
        for path in tracked:
            self.assertNotIn(path, forbidden_exact, f"Sensitive file is tracked in Git: {path}")
            self.assertFalse(
                path.endswith("tea_agent_specification.md"),
                f"Local specification must never be tracked: {path}",
            )
            self.assertFalse(
                path.startswith("data/") or "/user_data_dir/" in path,
                f"Runtime/personal path must never be tracked: {path}",
            )

    def test_example_configs_parse_cleanly(self) -> None:
        users_path = REPO_ROOT / "config/users.example.yaml"
        users = yaml.safe_load(users_path.read_text(encoding="utf-8"))
        self.assertIn("users", users)
        self.assertIn("groups", users)
        for group in users["groups"]:
            self.assertNotIn("personal", group.get("allowed_scopes", []))

        schedules = yaml.safe_load(
            (REPO_ROOT / "config/schedules.example.yaml").read_text(encoding="utf-8")
        )
        self.assertIn("schedules", schedules)
        self.assertIsInstance(schedules["schedules"], list)


class TestInvariantValidators(unittest.TestCase):
    """Self-tests proving the compose validator catches every forbidden pattern."""

    @staticmethod
    def _valid_service(**overrides: Any) -> dict[str, Any]:
        svc: dict[str, Any] = {
            "image": "example:latest",
            "user": "10001:10001",
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
        }
        svc.update(overrides)
        return svc

    def test_rejects_docker_sock(self) -> None:
        sock_mount = "/var/run/docker.sock:/var/run/docker.sock"
        doc = {"services": {"assistant": self._valid_service(volumes=[sock_mount])}}
        violations = validate_compose_document(doc)
        self.assertTrue(any("docker.sock" in v for v in violations))

    def test_rejects_missing_hardening_and_root_user(self) -> None:
        doc = {"services": {"assistant": {"image": "example:latest", "user": "0:0"}}}
        violations = validate_compose_document(doc)
        self.assertTrue(any("cap_drop" in v for v in violations))
        self.assertTrue(any("no-new-privileges:true" in v for v in violations))
        self.assertTrue(any("non-root user" in v for v in violations))

    def test_rejects_non_internal_networks(self) -> None:
        doc = {
            "networks": {"assistant_internal": {"internal": False}, "media_bridge": {}},
            "services": {},
        }
        violations = validate_compose_document(doc, is_root=True)
        self.assertEqual(len(violations), 2)

    def test_rejects_unauthorized_media_bridge_member(self) -> None:
        doc = {
            "services": {
                "radarr": self._valid_service(user="10002:10002", networks=["media_bridge"]),
            }
        }
        violations = validate_compose_document(doc)
        self.assertTrue(any("media_bridge" in v for v in violations))

    def test_rejects_pdf_parser_with_network(self) -> None:
        doc = {
            "services": {
                "pdf-parser": self._valid_service(
                    runtime="${UNTRUSTED_RUNTIME:-runc}",
                    networks=["assistant_internal"],
                )
            }
        }
        violations = validate_compose_document(doc)
        self.assertTrue(any("network_mode: none" in v for v in violations))

    def test_rejects_qbittorrent_outside_gluetun(self) -> None:
        doc = {
            "services": {
                "qbittorrent": self._valid_service(
                    user="10002:10002",
                    runtime="${UNTRUSTED_RUNTIME:-runc}",
                )
            }
        }
        violations = validate_compose_document(doc)
        self.assertTrue(any("service:gluetun" in v for v in violations))

    def test_rejects_assistant_mounting_media_data(self) -> None:
        doc = {
            "services": {
                "assistant": self._valid_service(volumes=["/data/media:/data/media:ro"]),
            }
        }
        violations = validate_compose_document(doc)
        self.assertTrue(any("media path" in v for v in violations))

    def test_accepts_assistant_mounting_skills_only(self) -> None:
        doc = {
            "services": {
                "assistant": self._valid_service(volumes=["/data/skills:/data/skills"]),
            }
        }
        self.assertEqual(validate_compose_document(doc), [])

    def test_rejects_untrusted_service_without_runtime(self) -> None:
        doc = {
            "services": {
                "cart-worker": self._valid_service(),
            }
        }
        violations = validate_compose_document(doc)
        self.assertTrue(any("UNTRUSTED_RUNTIME" in v for v in violations))

    def test_gluetun_exception_requires_net_admin_only_and_non_root_puid_pgid(self) -> None:
        valid_gluetun = {
            "image": "qmcgaw/gluetun:v3",
            "cap_drop": ["ALL"],
            "cap_add": ["NET_ADMIN"],
            "security_opt": ["no-new-privileges:true"],
            "environment": {"PUID": "${MEDIA_UID:-10002}", "PGID": "${MEDIA_GID:-10002}"},
        }
        self.assertEqual(validate_compose_document({"services": {"gluetun": valid_gluetun}}), [])

        bad_caps = {**valid_gluetun, "cap_add": ["NET_ADMIN", "SYS_ADMIN"]}
        bad_caps_violations = validate_compose_document({"services": {"gluetun": bad_caps}})
        self.assertTrue(any("NET_ADMIN" in v for v in bad_caps_violations))

        missing_puid = {**valid_gluetun, "environment": {"TZ": "UTC"}}
        puid_violations = validate_compose_document({"services": {"gluetun": missing_puid}})
        self.assertTrue(any("PUID/PGID" in v for v in puid_violations))


if __name__ == "__main__":
    unittest.main()

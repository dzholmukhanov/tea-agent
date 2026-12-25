"""Offline YAML, security policy, and matrix coverage tests for GitHub Actions workflows."""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
CI_WORKFLOW_PATH = WORKFLOWS_DIR / "ci.yml"
DOCKER_PUBLISH_WORKFLOW_PATH = WORKFLOWS_DIR / "docker-publish.yml"
ROOT_COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise AssertionError(f"{path} did not parse as a YAML mapping")
    return data


def _get_triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML 1.1 parses an unquoted `on:` key as boolean True.
    triggers = workflow.get("on")
    if triggers is None:
        triggers = workflow.get(True)
    if not isinstance(triggers, dict):
        raise AssertionError(f"Expected mapping for workflow triggers, got {type(triggers)!r}")
    return triggers


def _collect_run_scripts(job: dict[str, Any]) -> list[str]:
    scripts: list[str] = []
    for step in job.get("steps", []):
        if isinstance(step, dict) and isinstance(step.get("run"), str):
            scripts.append(step["run"])
    return scripts


def _find_step_by_uses(job: dict[str, Any], action_prefix: str) -> dict[str, Any]:
    for step in job.get("steps", []):
        if isinstance(step, dict):
            uses = str(step.get("uses", ""))
            if uses.startswith(action_prefix):
                return step
    raise AssertionError(f"Expected step using '{action_prefix}' in job steps")


def _all_workflow_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for job in (workflow.get("jobs") or {}).values():
        if isinstance(job, dict):
            for step in job.get("steps", []):
                if isinstance(step, dict):
                    steps.append(step)
    return steps


def _discover_app_dockerfile_contexts(root: Path = REPO_ROOT) -> set[str]:
    apps_dir = root / "apps"
    return {
        path.parent.relative_to(root).as_posix()
        for path in apps_dir.rglob("Dockerfile")
        if path.is_file()
    }


def _discover_compose_build_contexts(compose_path: Path = ROOT_COMPOSE_PATH) -> dict[str, str]:
    doc = _load_yaml(compose_path)
    contexts: dict[str, str] = {}
    for svc_name, svc in (doc.get("services") or {}).items():
        if not isinstance(svc, dict):
            continue
        build = svc.get("build")
        if isinstance(build, str):
            raw_ctx = build
        elif isinstance(build, dict) and isinstance(build.get("context"), str):
            raw_ctx = build["context"]
        else:
            continue
        contexts[svc_name] = Path(raw_ctx).as_posix().lstrip("./")
    return contexts


class TestWorkflowFilesAndHygiene(unittest.TestCase):
    """Verify workflow files exist, parse cleanly, and follow least-privilege hygiene."""

    def test_workflows_exist_and_gitkeep_removed(self) -> None:
        self.assertTrue(CI_WORKFLOW_PATH.is_file(), "ci.yml must exist")
        self.assertTrue(DOCKER_PUBLISH_WORKFLOW_PATH.is_file(), "docker-publish.yml must exist")
        self.assertFalse(
            (WORKFLOWS_DIR / ".gitkeep").exists(),
            ".github/workflows/.gitkeep should be removed once workflows are added",
        )

    def test_both_workflows_parse_as_valid_yaml(self) -> None:
        for path in (CI_WORKFLOW_PATH, DOCKER_PUBLISH_WORKFLOW_PATH):
            with self.subTest(workflow=path.name):
                doc = _load_yaml(path)
                self.assertIn("name", doc)
                self.assertIn("jobs", doc)
                self.assertIsInstance(doc["jobs"], dict)
                self.assertTrue(doc["jobs"], f"{path.name} must define at least one job")

    def test_no_pull_request_target_or_unpinned_actions(self) -> None:
        pinned_re = re.compile(r"^[^@\s]+@(v\d+(?:\.\d+)*|[0-9a-f]{40})$")
        for path in (CI_WORKFLOW_PATH, DOCKER_PUBLISH_WORKFLOW_PATH):
            with self.subTest(workflow=path.name):
                doc = _load_yaml(path)
                triggers = _get_triggers(doc)
                self.assertNotIn(
                    "pull_request_target",
                    triggers,
                    f"{path.name} must not use pull_request_target",
                )
                for step in _all_workflow_steps(doc):
                    uses = step.get("uses")
                    if uses is not None:
                        self.assertRegex(
                            str(uses),
                            pinned_re,
                            f"{path.name} action must be pinned to a version tag or SHA: {uses}",
                        )

    def test_top_level_least_privilege_permissions_and_concurrency(self) -> None:
        for path in (CI_WORKFLOW_PATH, DOCKER_PUBLISH_WORKFLOW_PATH):
            with self.subTest(workflow=path.name):
                doc = _load_yaml(path)
                self.assertEqual(
                    doc.get("permissions"),
                    {"contents": "read"},
                    f"{path.name} must declare minimal top-level permissions: {{contents: read}}",
                )
                concurrency = doc.get("concurrency")
                self.assertIsInstance(concurrency, dict, f"{path.name} must declare concurrency")
                self.assertIn("group", concurrency)
                self.assertIn("cancel-in-progress", concurrency)


class TestCIWorkflow(unittest.TestCase):
    """Verify .github/workflows/ci.yml gates, jobs, and commands."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = _load_yaml(CI_WORKFLOW_PATH)
        cls.jobs = cls.workflow["jobs"]

    def test_triggers_and_concurrency(self) -> None:
        triggers = _get_triggers(self.workflow)
        self.assertIn("push", triggers)
        self.assertIn("pull_request", triggers)
        push_branches = (triggers.get("push") or {}).get("branches", [])
        self.assertIn("main", push_branches)
        self.assertIs(self.workflow["concurrency"]["cancel-in-progress"], True)

    def test_no_job_escalates_permissions(self) -> None:
        for job_name, job in self.jobs.items():
            perms = job.get("permissions")
            if perms is not None:
                self.assertEqual(
                    perms,
                    {"contents": "read"},
                    f"CI job '{job_name}' must not request write permissions",
                )

    def test_test_and_lint_job(self) -> None:
        self.assertIn("test-and-lint", self.jobs)
        job = self.jobs["test-and-lint"]

        matrix_versions = set(
            str(v) for v in job.get("strategy", {}).get("matrix", {}).get("python-version", [])
        )
        self.assertEqual(matrix_versions, {"3.12", "3.13"})

        _find_step_by_uses(job, "actions/checkout@")
        _find_step_by_uses(job, "astral-sh/setup-uv@")

        scripts = _collect_run_scripts(job)
        joined = "\n".join(scripts)

        # Dev dependencies installed via uv
        self.assertIn("uv ", joined)
        for pkg in ("pyyaml", "pytest", "ruff"):
            self.assertIn(pkg, joined, f"test-and-lint must install '{pkg}'")

        # Hard Invariants gate runs before the full test suite
        invariants_idx = next(
            (i for i, s in enumerate(scripts) if "pytest tests/test_invariants.py" in s),
            None,
        )
        full_pytest_idx = next(
            (
                i
                for i, s in enumerate(scripts)
                if re.search(r"(^|\s)pytest(\s+-v)?\s*$", s, re.MULTILINE)
            ),
            None,
        )
        self.assertIsNotNone(invariants_idx, "test-and-lint must run tests/test_invariants.py")
        self.assertIsNotNone(full_pytest_idx, "test-and-lint must run full pytest suite")
        assert invariants_idx is not None and full_pytest_idx is not None
        self.assertLess(
            invariants_idx,
            full_pytest_idx,
            "Hard Invariants gate must run before the full pytest suite",
        )

        self.assertIn("ruff check .", joined)
        self.assertIn("ruff format --check .", joined)

    def test_security_gitleaks_job(self) -> None:
        self.assertIn("security-gitleaks", self.jobs)
        job = self.jobs["security-gitleaks"]

        checkout = _find_step_by_uses(job, "actions/checkout@")
        self.assertEqual(
            (checkout.get("with") or {}).get("fetch-depth"),
            0,
            "security-gitleaks must checkout full git history (fetch-depth: 0)",
        )

        # Support either official gitleaks-action or CLI invocation with .gitleaks.toml
        has_gitleaks_step = False
        has_config_ref = False
        for step in job.get("steps", []):
            uses = str(step.get("uses", ""))
            run_cmd = str(step.get("run", ""))
            env = step.get("env") or {}
            if uses.startswith("gitleaks/gitleaks-action@") or "gitleaks" in run_cmd:
                has_gitleaks_step = True
                if env.get("GITLEAKS_CONFIG") == ".gitleaks.toml" or ".gitleaks.toml" in run_cmd:
                    has_config_ref = True

        self.assertTrue(has_gitleaks_step, "security-gitleaks must invoke gitleaks")
        self.assertTrue(
            has_config_ref,
            "security-gitleaks must explicitly reference .gitleaks.toml",
        )

    def test_compose_validate_job(self) -> None:
        self.assertIn("compose-validate", self.jobs)
        job = self.jobs["compose-validate"]
        _find_step_by_uses(job, "actions/checkout@")

        joined = "\n".join(_collect_run_scripts(job))
        self.assertIn("cp .env.example .env", joined)
        self.assertIn("config/users.yaml", joined)
        self.assertIn("config/schedules.yaml", joined)
        expected_root_cmd = (
            "docker compose --profile assistant --profile media --profile cart-worker "
            "config --quiet"
        )
        expected_qsv_cmd = (
            "docker compose -f docker-compose.yml -f compose.intel-quicksync.yml "
            "--profile media config --quiet"
        )
        self.assertIn(expected_root_cmd, joined)
        self.assertIn(expected_qsv_cmd, joined)


class TestDockerPublishWorkflow(unittest.TestCase):
    """Verify docker-publish.yml policy, matrix coverage, and multi-arch config."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = _load_yaml(DOCKER_PUBLISH_WORKFLOW_PATH)
        cls.jobs = cls.workflow["jobs"]
        cls.build_job = cls.jobs["build-and-publish"]

    def test_triggers(self) -> None:
        triggers = _get_triggers(self.workflow)
        self.assertIn("push", triggers)
        self.assertIn("pull_request", triggers)
        self.assertIn("workflow_dispatch", triggers)

        push_cfg = triggers["push"] or {}
        self.assertIn("main", push_cfg.get("branches", []))
        self.assertIn("v*", push_cfg.get("tags", []))

    def test_scoped_permissions_and_pr_push_disabled(self) -> None:
        job_perms = self.build_job.get("permissions")
        self.assertEqual(
            job_perms,
            {"contents": "read", "packages": "write"},
            "build-and-publish must scope permissions to contents:read and packages:write only",
        )

        login_step = _find_step_by_uses(self.build_job, "docker/login-action@")
        login_if = str(login_step.get("if", ""))
        self.assertIn(
            "github.event_name != 'pull_request'",
            login_if,
            "GHCR login must be skipped on pull_request events",
        )

        build_step = _find_step_by_uses(self.build_job, "docker/build-push-action@")
        push_expr = str((build_step.get("with") or {}).get("push", ""))
        self.assertIn(
            "github.event_name != 'pull_request'",
            push_expr,
            "docker/build-push-action must disable push on pull_request events",
        )
        self.assertNotEqual(push_expr.lower(), "true")

    def test_matrix_dynamically_covers_all_app_dockerfiles_and_compose_builds(self) -> None:
        entries = self.build_job.get("strategy", {}).get("matrix", {}).get("include", [])
        self.assertIsInstance(entries, list)
        self.assertTrue(entries, "docker-publish matrix must not be empty")

        matrix_names = [entry["name"] for entry in entries]
        self.assertEqual(
            len(matrix_names),
            len(set(matrix_names)),
            "Duplicate image names in docker-publish matrix",
        )

        matrix_by_name = {
            entry["name"]: Path(entry["context"]).as_posix().lstrip("./") for entry in entries
        }
        repo_dockerfile_contexts = _discover_app_dockerfile_contexts()
        self.assertTrue(repo_dockerfile_contexts, "Expected apps/**/Dockerfile entries in repo")

        self.assertEqual(
            set(matrix_by_name.values()),
            repo_dockerfile_contexts,
            "docker-publish.yml matrix must cover 100% of apps/**/Dockerfile contexts "
            f"(missing: {sorted(repo_dockerfile_contexts - set(matrix_by_name.values()))}, "
            f"extra: {sorted(set(matrix_by_name.values()) - repo_dockerfile_contexts)})",
        )

        compose_builds = _discover_compose_build_contexts()
        self.assertEqual(
            matrix_by_name,
            compose_builds,
            "docker-publish.yml matrix names and contexts must match docker-compose.yml builds",
        )

    def test_multi_arch_ghcr_cache_and_build_args(self) -> None:
        _find_step_by_uses(self.build_job, "actions/checkout@")
        _find_step_by_uses(self.build_job, "docker/setup-qemu-action@v3")
        _find_step_by_uses(self.build_job, "docker/setup-buildx-action@v3")

        login_step = _find_step_by_uses(self.build_job, "docker/login-action@")
        login_registry = str((login_step.get("with") or {}).get("registry", ""))
        workflow_registry = str((self.workflow.get("env") or {}).get("REGISTRY", ""))
        uses_ghcr = "ghcr.io" in login_registry or (
            "REGISTRY" in login_registry and workflow_registry == "ghcr.io"
        )
        self.assertTrue(uses_ghcr, "docker/login-action must target ghcr.io")

        meta_step = _find_step_by_uses(self.build_job, "docker/metadata-action@v5")
        meta_images = str((meta_step.get("with") or {}).get("images", ""))
        self.assertIn(
            "ghcr.io/${{ github.repository_owner }}/tea-agent-${{ matrix.name }}",
            meta_images,
        )

        build_step = _find_step_by_uses(self.build_job, "docker/build-push-action@v6")
        build_with = build_step.get("with") or {}

        raw_platforms = str(build_with.get("platforms", ""))
        platforms = {p.strip() for p in raw_platforms.split(",") if p.strip()}
        self.assertEqual(platforms, {"linux/amd64", "linux/arm64"})

        cache_from = str(build_with.get("cache-from", ""))
        cache_to = str(build_with.get("cache-to", ""))
        self.assertIn("type=gha", cache_from)
        self.assertIn("type=gha", cache_to)
        self.assertIn("mode=max", cache_to)

        build_args = str(build_with.get("build-args", ""))
        self.assertIn("ASSISTANT_UID=10001", build_args)
        self.assertIn("ASSISTANT_GID=10001", build_args)


if __name__ == "__main__":
    unittest.main()

"""Offline tests for the generic starter pack, licensing, and public documentation."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from apps.assistant.auth import AuthRouter, ToolDefinition  # noqa: E402
from apps.assistant.scheduler import load_schedules_config  # noqa: E402
from apps.assistant.skills import SkillLoader  # noqa: E402

STARTER_DIR = REPO_ROOT / "examples" / "starter-household"
STARTER_SKILLS_DIR = STARTER_DIR / "skills"


def test_examples_gitkeep_removed_and_starter_readme_present() -> None:
    assert not (REPO_ROOT / "examples" / ".gitkeep").exists()
    readme = STARTER_DIR / "README.md"
    assert readme.is_file()
    text = readme.read_text(encoding="utf-8")
    assert "config/users.yaml" in text
    assert "config/schedules.yaml" in text
    assert "${DATA_DIR" in text and "/skills" in text


def test_starter_users_example_loads_and_enforces_group_isolation() -> None:
    router = AuthRouter.from_yaml_file(STARTER_DIR / "users.example.yaml")

    assert len(router.users) >= 2
    assert len(router.groups) >= 1
    assert router.admin_telegram_ids()

    for group in router.groups:
        assert group.allowed_scopes == frozenset({"shared"})
        assert "personal" not in group.allowed_scopes

    tools = [
        ToolDefinition(name="gmail.list_messages", scope="personal", server="gmail"),
        ToolDefinition(name="weather.get_forecast", scope="shared", server="weather"),
    ]

    admin_user = next(u for u in router.users if u.role == "admin")
    dm_ctx = router.authorize_private_dm(admin_user.telegram_user_id)
    assert [t.name for t in router.filter_tools(dm_ctx, tools)] == [
        "gmail.list_messages",
        "weather.get_forecast",
    ]

    group = router.groups[0]
    group_ctx = router.authorize_group_message(admin_user.telegram_user_id, group.id)
    assert [t.name for t in router.filter_tools(group_ctx, tools)] == ["weather.get_forecast"]


def test_starter_schedules_example_loads_and_matches_users_and_skills() -> None:
    router = AuthRouter.from_yaml_file(STARTER_DIR / "users.example.yaml")
    schedules_cfg = load_schedules_config(STARTER_DIR / "schedules.example.yaml")
    loader = SkillLoader(STARTER_SKILLS_DIR)

    assert schedules_cfg.version == 1
    assert schedules_cfg.timezone == "UTC"

    job_ids = {job.id for job in schedules_cfg.schedules}
    assert {"morning-weather-brief", "weekly-curated-books"} <= job_ids

    for job in schedules_cfg.schedules:
        ctx = router.build_scheduled_context(job.target_chat_id, job.id)
        assert ctx.chat_type == "scheduled"
        assert ctx.origin == "scheduled_job"
        if job.skill is not None:
            doc = loader.load_skill(job.skill)
            assert doc.content.strip()


def test_starter_skills_load_cleanly_with_skill_loader() -> None:
    loader = SkillLoader(STARTER_SKILLS_DIR)
    expected_skills = [
        "curated_bookstores.yaml",
        "grocery_store_mapping.yaml",
        "meal_planning.md",
        "morning_weather.md",
    ]
    assert loader.list_skills() == expected_skills

    for rel_path in expected_skills:
        doc = loader.load_skill(rel_path)
        assert doc.content.strip(), f"Starter skill {rel_path} must be non-empty"

    groceries = loader.load_skill("grocery_store_mapping.yaml")
    assert isinstance(groceries.parsed_yaml, dict)
    assert set(groceries.parsed_yaml["stores"].keys()) == {
        "example-grocer",
        "local-market",
        "neighborhood-pharmacy",
    }
    assert groceries.parsed_yaml["shopping_rules"]["cart_safety"]["allow_payment_handling"] is False

    books = loader.load_skill("curated_bookstores.yaml")
    assert isinstance(books.parsed_yaml, dict)
    urls = {store["url"] for store in books.parsed_yaml["bookstores"]}
    assert "https://books.example.com" in urls


def test_license_and_third_party_licenses_exist_and_cover_dependencies() -> None:
    license_path = REPO_ROOT / "LICENSE"
    assert license_path.is_file()
    license_text = license_path.read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "2026 tea-agent contributors" in license_text

    third_party_path = REPO_ROOT / "THIRD_PARTY_LICENSES.md"
    assert third_party_path.is_file()
    third_party_text = third_party_path.read_text(encoding="utf-8")
    assert "not redistributed" in third_party_text.lower()
    for upstream in (
        "Jellyfin",
        "Seerr",
        "Radarr",
        "Recyclarr",
        "Prowlarr",
        "Bazarr",
        "Gluetun",
        "qBittorrent",
        "Playwright",
        "LangGraph",
        "LangChain",
    ):
        assert upstream in third_party_text, f"Missing attribution for {upstream}"


def test_readme_links_and_roadmap_wave3_complete() -> None:
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for required_ref in (
        "--profile assistant",
        "--profile media",
        "--profile cart-worker",
        "make init",
        "make up-assistant",
        "make up-media",
        "make up-all",
        "compose.intel-quicksync.yml",
        "examples/starter-household",
        "make test",
        "make lint",
        "make security-check",
        "AGENTS.md",
        "ROADMAP.md",
        "docs/deployment.md",
        "docs/contracts/mcp-tools.md",
        "LICENSE",
        "THIRD_PARTY_LICENSES.md",
    ):
        assert required_ref in readme_text, f"README.md missing reference to {required_ref}"

    deployment_doc = REPO_ROOT / "docs" / "deployment.md"
    assert deployment_doc.is_file()
    assert "scripts/setup.py" in deployment_doc.read_text(encoding="utf-8")

    roadmap_text = (REPO_ROOT / "ROADMAP.md").read_text(encoding="utf-8")
    assert "## Wave 3 — Onboarding, Examples & CI/CD *(complete)*" in roadmap_text
    assert "- [ ]" not in roadmap_text

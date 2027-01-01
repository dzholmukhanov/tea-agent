"""Offline unit tests for scripts/setup.py onboarding, audit, and OAuth helper."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from apps.assistant.auth import AuthRouter  # noqa: E402
from apps.assistant.scheduler import load_schedules_config  # noqa: E402
from scripts import setup as setup_mod  # noqa: E402


def _seed_workspace(tmp_path: Path, *, copy_env_example: bool = True) -> Path:
    """Prepare an isolated temporary repo root so real repo files are never touched."""
    if copy_env_example:
        shutil.copy2(REPO_ROOT / ".env.example", tmp_path / ".env.example")
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        REPO_ROOT / "config" / "users.example.yaml",
        tmp_path / "config" / "users.example.yaml",
    )
    shutil.copy2(
        REPO_ROOT / "config" / "schedules.example.yaml",
        tmp_path / "config" / "schedules.example.yaml",
    )
    return tmp_path


def _write_json(path: Path, payload: dict[str, object], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, mode)


class TestNonInteractiveSetup:
    def test_generates_valid_configs_and_permissions(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        data_dir = tmp_path / "nonexistent-data"
        lines: list[str] = []

        rc = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--tz",
                "Etc/UTC",
                "--assistant-uid",
                "11001",
                "--media-uid",
                "11002",
                "--data-dir",
                str(data_dir),
                "--llm-provider",
                "openai",
                "--untrusted-runtime",
                "runsc",
                "--user-id",
                "morgan",
                "--telegram-user-id",
                "200000001",
                "--group-id",
                "-1000000000099",
                "--group-name",
                "family-chat",
            ],
            output_fn=lines.append,
        )

        assert rc == 0

        env_path = ws / ".env"
        assert env_path.is_file()
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600

        env_values = setup_mod.parse_env_file(env_path)
        assert env_values["TZ"] == "Etc/UTC"
        assert env_values["ASSISTANT_UID"] == "11001"
        assert env_values["ASSISTANT_GID"] == "11001"
        assert env_values["MEDIA_UID"] == "11002"
        assert env_values["MEDIA_GID"] == "11002"
        assert env_values["ASSISTANT_UID"] != env_values["MEDIA_UID"]
        assert env_values["DATA_DIR"] == str(data_dir)
        assert env_values["LLM_PROVIDER"] == "openai"
        assert env_values["UNTRUSTED_RUNTIME"] == "runsc"
        assert env_values["LANGSMITH_TRACING"] == "false"
        assert env_values["LANGSMITH_GATEWAY"] == ""
        # Preserved template entries from .env.example
        assert env_values["WEATHER_PROVIDER"] == "open-meteo"

        # Validate users.yaml directly via AuthRouter
        users_path = ws / "config" / "users.yaml"
        router = AuthRouter.from_yaml_file(users_path)
        assert len(router.users) == 1
        assert router.users[0].id == "morgan"
        assert router.users[0].telegram_user_id == 200000001
        assert router.users[0].role == "admin"
        assert len(router.groups) == 1
        assert router.groups[0].id == -1000000000099
        assert router.groups[0].name == "family-chat"
        assert router.groups[0].allowed_scopes == frozenset({"shared"})

        # Validate schedules.yaml directly via load_schedules_config
        schedules_path = ws / "config" / "schedules.yaml"
        sched_cfg = load_schedules_config(schedules_path)
        assert sched_cfg.version == 1
        assert sched_cfg.timezone == "Etc/UTC"
        assert len(sched_cfg.schedules) >= 1
        assert all(job.target_chat_id == -1000000000099 for job in sched_cfg.schedules)

        # Isolated token directories with 0700 permissions
        gmail_dir = ws / "config" / "tokens" / "gmail"
        calendar_dir = ws / "config" / "tokens" / "calendar"
        assert gmail_dir.is_dir()
        assert calendar_dir.is_dir()
        assert stat.S_IMODE(gmail_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(calendar_dir.stat().st_mode) == 0o700

        # Missing DATA_DIR produces non-fatal chown guidance
        joined = "\n".join(lines)
        assert "chown -R 11001:11001" in joined
        assert "chown -R 11002:11002" in joined

    def test_rejects_duplicate_uids_and_root_uid(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        lines: list[str] = []

        rc_dup = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--assistant-uid",
                "10005",
                "--media-uid",
                "10005",
            ],
            output_fn=lines.append,
        )
        assert rc_dup == 1
        assert not (ws / ".env").exists()
        assert any("distinct" in line for line in lines)

        lines.clear()
        rc_root = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--assistant-uid",
                "0",
                "--media-uid",
                "10002",
            ],
            output_fn=lines.append,
        )
        assert rc_root == 1
        assert not (ws / ".env").exists()

    def test_rejects_invalid_provider_and_runtime(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        lines: list[str] = []

        rc = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--llm-provider",
                "unknown-provider",
                "--untrusted-runtime",
                "docker-legacy",
            ],
            output_fn=lines.append,
        )
        assert rc == 1
        assert not (ws / ".env").exists()
        assert any("LLM_PROVIDER" in line for line in lines)
        assert any("UNTRUSTED_RUNTIME" in line for line in lines)

    def test_synthesizes_env_when_template_absent(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path, copy_env_example=False)
        rc = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--data-dir",
                str(tmp_path / "data"),
            ],
            output_fn=lambda _line: None,
        )
        assert rc == 0
        env_path = ws / ".env"
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
        env_values = setup_mod.parse_env_file(env_path)
        assert env_values["LANGSMITH_TRACING"] == "false"
        assert env_values["LANGSMITH_GATEWAY"] == ""
        assert env_values["ASSISTANT_UID"] == "10001"
        assert env_values["MEDIA_UID"] == "10002"


class TestInteractiveFlow:
    def test_interactive_prompts_with_retry_on_invalid_input(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        responses = iter(
            [
                "America/New_York",  # TZ
                "0",  # invalid root Assistant UID -> retry
                "12001",  # valid Assistant UID
                "12001",  # duplicate Media UID -> retry
                "12002",  # valid distinct Media UID
                str(tmp_path / "host-data"),  # DATA_DIR
                "bad-llm",  # invalid provider -> retry
                "google",  # valid provider
                "runsc",  # UNTRUSTED_RUNTIME
                "jordan",  # user_id
                "300000001",  # telegram_user_id
                "-1000000000123",  # group_id
                "home-group",  # group_name
            ]
        )
        prompts_seen: list[str] = []
        output_lines: list[str] = []

        def fake_input(prompt: str) -> str:
            prompts_seen.append(prompt)
            return next(responses)

        rc = setup_mod.main(
            ["--repo-root", str(ws)],
            input_fn=fake_input,
            output_fn=output_lines.append,
        )

        assert rc == 0
        assert len(prompts_seen) == 13
        assert any("MEDIA_UID must differ from ASSISTANT_UID" in line for line in output_lines)

        env_values = setup_mod.parse_env_file(ws / ".env")
        assert env_values["TZ"] == "America/New_York"
        assert env_values["ASSISTANT_UID"] == "12001"
        assert env_values["MEDIA_UID"] == "12002"
        assert env_values["LLM_PROVIDER"] == "google"
        assert env_values["UNTRUSTED_RUNTIME"] == "runsc"
        assert env_values["LANGSMITH_TRACING"] == "false"
        assert env_values["LANGSMITH_GATEWAY"] == ""

        router = AuthRouter.from_yaml_file(ws / "config" / "users.yaml")
        assert router.users[0].id == "jordan"
        assert router.groups[0].id == -1000000000123
        assert router.groups[0].allowed_scopes == frozenset({"shared"})

        sched = load_schedules_config(ws / "config" / "schedules.yaml")
        assert sched.timezone == "America/New_York"
        assert sched.schedules[0].target_chat_id == -1000000000123

    def test_interactive_accepts_all_defaults(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        rc = setup_mod.main(
            ["--repo-root", str(ws)],
            input_fn=lambda _prompt: "",
            output_fn=lambda _line: None,
        )
        assert rc == 0
        env_values = setup_mod.parse_env_file(ws / ".env")
        assert env_values["TZ"] == "UTC"
        assert env_values["ASSISTANT_UID"] == "10001"
        assert env_values["MEDIA_UID"] == "10002"
        assert env_values["LLM_PROVIDER"] == "anthropic"


class TestNoOverwriteAndForce:
    def test_never_clobbers_existing_files_without_force(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        setup_mod.main(
            ["--repo-root", str(ws), "--non-interactive", "--tz", "UTC"],
            output_fn=lambda _line: None,
        )

        # Put custom sentinel content in existing local files
        env_path = ws / ".env"
        users_path = ws / "config" / "users.yaml"
        schedules_path = ws / "config" / "schedules.yaml"
        env_path.write_text("TZ=Custom/KeepMe\nLANGSMITH_TRACING=false\n", encoding="utf-8")
        os.chmod(env_path, 0o600)
        users_original = users_path.read_text(encoding="utf-8") + "# keep-users\n"
        users_path.write_text(users_original, encoding="utf-8")
        schedules_original = schedules_path.read_text(encoding="utf-8") + "# keep-schedules\n"
        schedules_path.write_text(schedules_original, encoding="utf-8")

        skip_output: list[str] = []
        rc = setup_mod.main(
            ["--repo-root", str(ws), "--non-interactive", "--tz", "Europe/London"],
            output_fn=skip_output.append,
        )
        assert rc == 0
        assert "Custom/KeepMe" in env_path.read_text(encoding="utf-8")
        assert users_path.read_text(encoding="utf-8") == users_original
        assert schedules_path.read_text(encoding="utf-8") == schedules_original
        assert sum("[SKIP]" in line for line in skip_output) == 3

        # With --force, files are overwritten cleanly
        rc_force = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--force",
                "--tz",
                "Europe/London",
            ],
            output_fn=lambda _line: None,
        )
        assert rc_force == 0
        assert setup_mod.parse_env_file(env_path)["TZ"] == "Europe/London"
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
        assert "# keep-users" not in users_path.read_text(encoding="utf-8")
        assert "# keep-schedules" not in schedules_path.read_text(encoding="utf-8")


class TestCheckMode:
    def _bootstrap_valid(self, tmp_path: Path) -> Path:
        ws = _seed_workspace(tmp_path)
        rc = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--data-dir",
                str(tmp_path / "missing-data-dir"),
            ],
            output_fn=lambda _line: None,
        )
        assert rc == 0
        return ws

    def test_check_passes_on_valid_setup_even_without_data_dir(self, tmp_path: Path) -> None:
        ws = self._bootstrap_valid(tmp_path)
        _write_json(
            ws / "config" / "tokens" / "gmail" / "alice_gmail.json",
            {
                "user_id": "alice",
                "access_token": "example-access-placeholder",
                "refresh_token": "example-refresh-placeholder",
                "token_uri": "https://oauth2.googleapis.com/token",
                "scopes": list(setup_mod.ALLOWED_GMAIL_SCOPES),
            },
            mode=0o600,
        )
        _write_json(
            ws / "config" / "tokens" / "calendar" / "calendar.json",
            {
                "access_token": "example-cal-access",
                "refresh_token": "example-cal-refresh",
                "token_uri": "https://oauth2.googleapis.com/token",
                "scopes": [setup_mod.DEFAULT_CALENDAR_SCOPE],
            },
            mode=0o600,
        )

        lines: list[str] = []
        rc = setup_mod.main(["--repo-root", str(ws), "--check"], output_fn=lines.append)
        assert rc == 0
        joined = "\n".join(lines)
        assert "0 error(s)" in joined
        assert "chown -R 10001:10001" in joined
        assert "chown -R 10002:10002" in joined

    def test_check_is_read_only_on_empty_workspace(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        lines: list[str] = []
        rc = setup_mod.main(["--repo-root", str(ws), "--check"], output_fn=lines.append)
        assert rc == 1
        assert not (ws / ".env").exists()
        assert not (ws / "config" / "users.yaml").exists()
        assert not (ws / "config" / "tokens").exists()

    def test_check_flags_langsmith_tracing_and_duplicate_uids(self, tmp_path: Path) -> None:
        ws = self._bootstrap_valid(tmp_path)
        env_path = ws / ".env"
        content = env_path.read_text(encoding="utf-8")
        content = content.replace("LANGSMITH_TRACING=false", "LANGSMITH_TRACING=true")
        content = content.replace("LANGSMITH_GATEWAY=", "LANGSMITH_GATEWAY=https://bad.example")
        content = content.replace("MEDIA_UID=10002", "MEDIA_UID=10001")
        env_path.write_text(content, encoding="utf-8")
        os.chmod(env_path, 0o600)

        lines: list[str] = []
        rc = setup_mod.main(["--repo-root", str(ws), "--check"], output_fn=lines.append)
        assert rc == 1
        joined = "\n".join(lines)
        assert "LANGSMITH_TRACING" in joined
        assert "LANGSMITH_GATEWAY" in joined
        assert "ASSISTANT_UID and MEDIA_UID MUST be distinct" in joined

    def test_check_flags_over_permissive_env_and_token_modes(self, tmp_path: Path) -> None:
        ws = self._bootstrap_valid(tmp_path)
        os.chmod(ws / ".env", 0o644)
        os.chmod(ws / "config" / "tokens" / "gmail", 0o755)  # noqa: S103
        _write_json(
            ws / "config" / "tokens" / "gmail" / "alice_gmail.json",
            {
                "user_id": "alice",
                "refresh_token": "example-refresh",
                "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
            },
            mode=0o644,
        )

        lines: list[str] = []
        rc = setup_mod.main(["--repo-root", str(ws), "--check"], output_fn=lines.append)
        assert rc == 1
        joined = "\n".join(lines)
        assert ".env: over-permissive file mode" in joined
        assert "over-permissive directory mode" in joined
        assert "alice_gmail.json: over-permissive file mode" in joined

    def test_check_flags_invalid_group_scope_and_invalid_token_scopes(self, tmp_path: Path) -> None:
        ws = self._bootstrap_valid(tmp_path)

        # Violate shared-only group invariant
        users_path = ws / "config" / "users.yaml"
        users_data = yaml.safe_load(users_path.read_text(encoding="utf-8"))
        users_data["groups"][0]["allowed_scopes"] = ["shared", "personal"]
        users_path.write_text(yaml.safe_dump(users_data), encoding="utf-8")

        # Put a disallowed full-access mail scope in a Gmail token file
        _write_json(
            ws / "config" / "tokens" / "gmail" / "alice_gmail.json",
            {
                "user_id": "alice",
                "refresh_token": "example-refresh",
                "scopes": ["https://mail.google.com/"],
            },
            mode=0o600,
        )

        lines: list[str] = []
        rc = setup_mod.main(["--repo-root", str(ws), "--check"], output_fn=lines.append)
        assert rc == 1
        joined = "\n".join(lines)
        assert "MUST NOT declare 'personal'" in joined
        assert "disallowed gmail OAuth scope" in joined

    def test_check_flags_bad_schedule_and_token_owner_mismatch(self, tmp_path: Path) -> None:
        ws = self._bootstrap_valid(tmp_path)

        schedules_path = ws / "config" / "schedules.yaml"
        sched_data = yaml.safe_load(schedules_path.read_text(encoding="utf-8"))
        sched_data["schedules"][0]["cron"] = "invalid-cron"
        schedules_path.write_text(yaml.safe_dump(sched_data), encoding="utf-8")

        _write_json(
            ws / "config" / "tokens" / "gmail" / "alice_gmail.json",
            {
                "user_id": "bob",
                "refresh_token": "example-refresh",
                "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
            },
            mode=0o600,
        )

        lines: list[str] = []
        rc = setup_mod.main(["--repo-root", str(ws), "--check"], output_fn=lines.append)
        assert rc == 1
        joined = "\n".join(lines)
        assert "cron must have 5 fields" in joined
        assert "token owner mismatch" in joined


class TestOAuthHelper:
    def test_consent_urls_enforce_strict_allowed_scopes(self) -> None:
        gmail_url = setup_mod.build_gmail_consent_url(
            client_id="demo-client-id",
            state="gmail-alice",
        )
        parsed_gmail = urlparse(gmail_url)
        gmail_params = parse_qs(parsed_gmail.query)
        assert parsed_gmail.scheme == "https"
        assert parsed_gmail.netloc == "accounts.google.com"
        gmail_scopes = gmail_params["scope"][0].split()
        assert len(gmail_scopes) == 3
        assert set(gmail_scopes) == set(setup_mod.ALLOWED_GMAIL_SCOPES)
        for scope in gmail_scopes:
            assert scope in setup_mod.ALLOWED_GMAIL_SCOPES_SET

        cal_url = setup_mod.build_calendar_consent_url(client_id="demo-client-id")
        cal_params = parse_qs(urlparse(cal_url).query)
        cal_scopes = cal_params["scope"][0].split()
        assert cal_scopes == [setup_mod.DEFAULT_CALENDAR_SCOPE]
        assert all(scope in setup_mod.ALLOWED_CALENDAR_SCOPES for scope in cal_scopes)

        with pytest.raises(ValueError, match="Disallowed Calendar OAuth scope"):
            setup_mod.build_calendar_consent_url(scopes=["https://www.googleapis.com/auth/drive"])

    def test_oauth_helper_cli_prints_urls_and_validates_tokens(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        setup_mod.ensure_token_dirs(ws)
        _write_json(
            ws / "config" / "tokens" / "gmail" / "alice_gmail.json",
            {
                "user_id": "alice",
                "refresh_token": "valid-refresh-token",
                "scopes": list(setup_mod.ALLOWED_GMAIL_SCOPES),
            },
            mode=0o600,
        )
        _write_json(
            ws / "config" / "tokens" / "calendar" / "calendar.json",
            {
                "refresh_token": "valid-cal-token",
                "scopes": [setup_mod.DEFAULT_CALENDAR_SCOPE],
            },
            mode=0o600,
        )

        lines: list[str] = []
        rc = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--oauth-helper",
                "--client-id",
                "my-client.apps.googleusercontent.com",
            ],
            output_fn=lines.append,
        )
        assert rc == 0
        joined = "\n".join(lines)
        assert "gmail.readonly" in joined
        assert "gmail.modify" in joined
        assert "gmail.compose" in joined
        assert "https://www.googleapis.com/auth/calendar" in joined
        assert "alice_gmail.json" in joined
        assert "Valid gmail OAuth token: alice_gmail.json" in joined
        assert "Valid calendar OAuth token: calendar.json" in joined

    def test_oauth_helper_rejects_disallowed_scopes_and_symlinks(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        setup_mod.ensure_token_dirs(ws)

        # Disallowed Gmail scope
        _write_json(
            ws / "config" / "tokens" / "gmail" / "alice_gmail.json",
            {
                "user_id": "alice",
                "refresh_token": "example-refresh",
                "scopes": [
                    "https://www.googleapis.com/auth/gmail.readonly",
                    "https://mail.google.com/",
                ],
            },
            mode=0o600,
        )
        # Disallowed Calendar scope
        _write_json(
            ws / "config" / "tokens" / "calendar" / "calendar.json",
            {
                "refresh_token": "example-refresh",
                "scopes": ["https://www.googleapis.com/auth/drive"],
            },
            mode=0o600,
        )
        # Symlink token file
        outside = tmp_path / "outside.json"
        _write_json(
            outside,
            {
                "user_id": "bob",
                "refresh_token": "example-refresh",
                "scopes": list(setup_mod.ALLOWED_GMAIL_SCOPES),
            },
            mode=0o600,
        )
        (ws / "config" / "tokens" / "gmail" / "bob_gmail.json").symlink_to(outside)

        lines: list[str] = []
        rc = setup_mod.main(["--repo-root", str(ws), "--oauth-helper"], output_fn=lines.append)
        assert rc == 1
        joined = "\n".join(lines)
        assert "disallowed gmail OAuth scope" in joined
        assert "disallowed calendar OAuth scope" in joined
        assert "symlink token files are forbidden" in joined

    def test_token_validator_supports_space_scope_and_flags_bad_uri_or_creds(
        self, tmp_path: Path
    ) -> None:
        valid_space = tmp_path / "alice_gmail.json"
        _write_json(
            valid_space,
            {
                "user_id": "alice",
                "access_token": "example-token",
                "token_uri": "https://oauth2.googleapis.com/token",
                "scope": " ".join(setup_mod.ALLOWED_GMAIL_SCOPES),
            },
            mode=0o600,
        )
        assert setup_mod.validate_token_file(valid_space, kind="gmail") == []

        bad_token = tmp_path / "bob_gmail.json"
        _write_json(
            bad_token,
            {
                "user_id": "bob",
                "token_uri": "http://insecure.example/token",
                "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
            },
            mode=0o600,
        )
        errs = setup_mod.validate_token_file(bad_token, kind="gmail")
        assert any("missing access/refresh credential" in err for err in errs)
        assert any("https://" in err for err in errs)


class TestDataDirAndStarterSkills:
    def test_data_dir_layout_missing_and_partial(self, tmp_path: Path) -> None:
        missing = tmp_path / "does-not-exist"
        rep_missing = setup_mod.check_data_dir_layout(
            missing,
            assistant_uid=10001,
            assistant_gid=10001,
            media_uid=10002,
            media_gid=10002,
        )
        assert rep_missing.exists is False
        assert set(rep_missing.missing_subdirs) == {"skills", "torrents", "media", "config"}
        assert any(
            "10001:10001" in cmd and "skills" in cmd for cmd in rep_missing.guidance_commands
        )
        assert any("10002:10002" in cmd and "media" in cmd for cmd in rep_missing.guidance_commands)

        partial = tmp_path / "partial-data"
        (partial / "skills").mkdir(parents=True)
        (partial / "media").mkdir(parents=True)
        rep_partial = setup_mod.check_data_dir_layout(
            partial,
            assistant_uid=10001,
            assistant_gid=10001,
            media_uid=10002,
            media_gid=10002,
        )
        assert rep_partial.exists is True
        assert set(rep_partial.missing_subdirs) == {"torrents", "config"}
        # Current user UID on dev host typically differs from 10001/10002
        if os.getuid() != 10001:
            assert any("skills" in m for m in rep_partial.ownership_mismatches)

    def test_copy_starter_skills_respects_no_overwrite_and_force(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        starter_skills = ws / "examples" / "starter-household" / "skills"
        starter_skills.mkdir(parents=True)
        (starter_skills / "morning_weather.md").write_text("# Morning Weather\n", encoding="utf-8")
        (starter_skills / "meal_planning.md").write_text("# Meal Planning\n", encoding="utf-8")
        (starter_skills / ".gitkeep").write_text("", encoding="utf-8")

        data_dir = tmp_path / "data"
        rc = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--data-dir",
                str(data_dir),
                "--copy-starter-skills",
            ],
            output_fn=lambda _line: None,
        )
        assert rc == 0
        assert (data_dir / "skills" / "morning_weather.md").read_text(
            encoding="utf-8"
        ) == "# Morning Weather\n"
        assert (data_dir / "skills" / "meal_planning.md").read_text(
            encoding="utf-8"
        ) == "# Meal Planning\n"
        assert not (data_dir / "skills" / ".gitkeep").exists()

        # Customize one skill and re-run without --force -> preserved
        (data_dir / "skills" / "morning_weather.md").write_text(
            "# Custom Weather\n", encoding="utf-8"
        )
        res_skip = setup_mod.copy_starter_skills(ws, data_dir, force=False)
        assert res_skip.copied == ()
        assert set(res_skip.skipped) == {"morning_weather.md", "meal_planning.md"}
        assert (data_dir / "skills" / "morning_weather.md").read_text(
            encoding="utf-8"
        ) == "# Custom Weather\n"

        # With --force -> overwritten
        res_force = setup_mod.copy_starter_skills(ws, data_dir, force=True)
        assert set(res_force.copied) == {"morning_weather.md", "meal_planning.md"}
        assert (data_dir / "skills" / "morning_weather.md").read_text(
            encoding="utf-8"
        ) == "# Morning Weather\n"

    def test_copy_starter_skills_handles_missing_source_cleanly(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        data_dir = tmp_path / "data"
        lines: list[str] = []
        rc = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--data-dir",
                str(data_dir),
                "--copy-starter-skills",
            ],
            output_fn=lines.append,
        )
        assert rc == 0
        assert any("No starter skills found" in line for line in lines)


class TestHostGpuGidDetection:
    def test_detects_gids_from_grp_and_falls_back_when_missing(self, tmp_path: Path) -> None:
        class _FakeGroup:
            def __init__(self, gid: int) -> None:
                self.gr_gid = gid

        class _FakeGrp:
            def __init__(self, mapping: dict[str, int]) -> None:
                self._mapping = mapping

            def getgrnam(self, name: str) -> _FakeGroup:
                if name not in self._mapping:
                    raise KeyError(name)
                return _FakeGroup(self._mapping[name])

        missing_dri = tmp_path / "no-renderD128"
        render_gid, video_gid = setup_mod.detect_host_gpu_gids(
            missing_dri,
            grp_module=_FakeGrp({"render": 993, "video": 44}),
        )
        assert (render_gid, video_gid) == (993, 44)

        fallback_render, fallback_video = setup_mod.detect_host_gpu_gids(
            missing_dri,
            grp_module=_FakeGrp({}),
        )
        assert (fallback_render, fallback_video) == (
            setup_mod.DEFAULT_RENDER_GID,
            setup_mod.DEFAULT_VIDEO_GID,
        )

    def test_cli_render_and_video_gid_overrides(self, tmp_path: Path) -> None:
        ws = _seed_workspace(tmp_path)
        rc = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--render-gid",
                "992",
                "--video-gid",
                "45",
            ],
            output_fn=lambda _line: None,
        )
        assert rc == 0
        env_values = setup_mod.parse_env_file(ws / ".env")
        assert env_values["RENDER_GID"] == "992"
        assert env_values["VIDEO_GID"] == "45"

        rc_bad = setup_mod.main(
            [
                "--repo-root",
                str(ws),
                "--non-interactive",
                "--force",
                "--render-gid",
                "0",
            ],
            output_fn=lambda _line: None,
        )
        assert rc_bad == 1

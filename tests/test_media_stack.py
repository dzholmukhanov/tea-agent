"""Unit tests for the hardened 4K media stack, Intel Quick Sync override, and Recyclarr config."""

from __future__ import annotations

import copy
import re
import sys
import unittest
from pathlib import Path
from typing import Any

import yaml

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_invariants import validate_compose_document  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
MEDIA_COMPOSE_PATH = REPO_ROOT / "stacks/media/compose.yml"
ROOT_COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"
QUICKSYNC_COMPOSE_PATH = REPO_ROOT / "compose.intel-quicksync.yml"
RECYCLARR_DIR = REPO_ROOT / "stacks/media/recyclarr"
RECYCLARR_CONFIG_PATH = RECYCLARR_DIR / "recyclarr.yml"

EXPECTED_MEDIA_SERVICES = {
    "jellyfin",
    "seerr",
    "radarr",
    "recyclarr",
    "prowlarr",
    "bazarr",
    "gluetun",
    "qbittorrent",
}

TRASH_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class _RecyclarrEnvVar:
    """Represents a Recyclarr `!env_var` YAML scalar tag."""

    def __init__(self, name: str) -> None:
        self.name = name


class _RecyclarrLoader(yaml.SafeLoader):
    """YAML SafeLoader extended with Recyclarr's `!env_var` tag."""


def _construct_env_var(loader: yaml.SafeLoader, node: yaml.Node) -> _RecyclarrEnvVar:
    if not isinstance(node, yaml.ScalarNode):
        raise yaml.constructor.ConstructorError(
            None, None, "expected a scalar node for !env_var", node.start_mark
        )
    return _RecyclarrEnvVar(loader.construct_scalar(node))


_RecyclarrLoader.add_constructor("!env_var", _construct_env_var)


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise AssertionError(f"{path} did not parse as a YAML mapping")
    return data


def _load_recyclarr(path: Path) -> dict[str, Any]:
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=_RecyclarrLoader)  # noqa: S506
    if not isinstance(data, dict):
        raise AssertionError(f"{path} did not parse as a YAML mapping")
    return data


class TestMediaComposeStack(unittest.TestCase):
    """Validates stacks/media/compose.yml against security and architecture requirements."""

    def setUp(self) -> None:
        self.doc = _load_yaml(MEDIA_COMPOSE_PATH)
        self.services: dict[str, dict[str, Any]] = self.doc["services"]

    def test_passes_repo_invariant_validator(self) -> None:
        self.assertEqual(validate_compose_document(self.doc, is_root=False), [])

    def test_contains_exact_expected_services_under_media_profile(self) -> None:
        self.assertEqual(set(self.services.keys()), EXPECTED_MEDIA_SERVICES)
        for name, svc in self.services.items():
            with self.subTest(service=name):
                self.assertIn("media", svc.get("profiles", []))

    def test_every_service_is_hardened_and_runs_as_media_uid(self) -> None:
        for name, svc in self.services.items():
            with self.subTest(service=name):
                self.assertIn("ALL", svc.get("cap_drop", []))
                self.assertIn("no-new-privileges:true", svc.get("security_opt", []))
                self.assertIsNot(svc.get("privileged"), True)
                if name == "gluetun":
                    self.assertNotIn("user", svc)
                    env = svc.get("environment", {})
                    self.assertEqual(env.get("PUID"), "${MEDIA_UID:-10002}")
                    self.assertEqual(env.get("PGID"), "${MEDIA_GID:-10002}")
                else:
                    self.assertEqual(svc.get("user"), "${MEDIA_UID:-10002}:${MEDIA_GID:-10002}")

    def test_network_boundaries_and_media_bridge_isolation(self) -> None:
        networks = self.doc.get("networks", {})
        self.assertIn("media_internal", networks)
        self.assertIn("media_bridge", networks)
        self.assertIs(networks["media_bridge"].get("internal"), True)

        self.assertEqual(
            set(self.services["seerr"]["networks"]), {"media_internal", "media_bridge"}
        )
        self.assertIn("${SEERR_BIND_IP:-127.0.0.1}:5055:5055", self.services["seerr"]["ports"])

        for name in ("jellyfin", "radarr", "recyclarr", "prowlarr", "bazarr", "gluetun"):
            with self.subTest(service=name):
                self.assertEqual(set(self.services[name]["networks"]), {"media_internal"})

    def test_gluetun_wireguard_killswitch_configuration(self) -> None:
        gluetun = self.services["gluetun"]
        self.assertEqual(gluetun.get("cap_add"), ["NET_ADMIN"])
        self.assertIn("/dev/net/tun:/dev/net/tun", gluetun.get("devices", []))
        self.assertIn("healthcheck", gluetun)
        hc_test = gluetun["healthcheck"].get("test")
        self.assertIsInstance(hc_test, list)
        self.assertIn(hc_test[0], {"CMD", "CMD-SHELL", "NONE"})
        self.assertIn("127.0.0.1:8080:8080", gluetun.get("ports", []))

        env = gluetun.get("environment", {})
        self.assertEqual(env.get("VPN_SERVICE_PROVIDER"), "${VPN_SERVICE_PROVIDER:-}")
        self.assertEqual(env.get("VPN_TYPE"), "${VPN_TYPE:-wireguard}")
        self.assertEqual(env.get("WIREGUARD_PRIVATE_KEY"), "${WIREGUARD_PRIVATE_KEY:-}")
        self.assertEqual(env.get("WIREGUARD_ADDRESSES"), "${WIREGUARD_ADDRESSES:-}")
        self.assertEqual(env.get("SERVER_COUNTRIES"), "${VPN_SERVER_COUNTRIES:-}")
        self.assertEqual(env.get("FIREWALL"), "on")
        self.assertEqual(env.get("DNS_SERVER"), "on")
        self.assertEqual(env.get("HEALTH_SMALL_CHECK_TYPE"), "dns")
        self.assertEqual(env.get("UPDATER_PERIOD"), "480h")
        self.assertNotIn("DOT", env)

    def test_qbittorrent_routes_exclusively_through_gluetun_with_untrusted_runtime(self) -> None:
        qbt = self.services["qbittorrent"]
        self.assertEqual(qbt.get("network_mode"), "service:gluetun")
        self.assertEqual(qbt.get("runtime"), "${UNTRUSTED_RUNTIME:-runc}")
        self.assertNotIn("networks", qbt)
        self.assertNotIn("ports", qbt)
        self.assertEqual(
            qbt.get("depends_on", {}).get("gluetun", {}).get("condition"),
            "service_healthy",
        )

    def test_volume_isolation_and_atomic_hardlink_mounts(self) -> None:
        jellyfin_vols = self.services["jellyfin"].get("volumes", [])
        self.assertIn("${DATA_DIR:-/data}/media:/data/media:ro", jellyfin_vols)
        self.assertNotIn("${DATA_DIR:-/data}:/data", jellyfin_vols)

        for name in ("radarr", "qbittorrent", "bazarr"):
            with self.subTest(service=name):
                self.assertIn("${DATA_DIR:-/data}:/data", self.services[name].get("volumes", []))

        recyclarr_vols = self.services["recyclarr"].get("volumes", [])
        self.assertIn("./recyclarr/recyclarr.yml:/config/recyclarr.yml:ro", recyclarr_vols)

        for name in ("seerr", "prowlarr", "gluetun"):
            with self.subTest(service=name):
                vols = self.services[name].get("volumes", [])
                self.assertNotIn("${DATA_DIR:-/data}:/data", vols)
                self.assertFalse(any("/data/media" in v for v in vols))

    def test_merges_cleanly_with_root_compose_networks(self) -> None:
        root_doc = _load_yaml(ROOT_COMPOSE_PATH)
        merged_networks = dict(root_doc.get("networks", {}))
        for net_name, net_cfg in self.doc.get("networks", {}).items():
            if net_name in merged_networks:
                self.assertEqual(
                    merged_networks[net_name],
                    net_cfg,
                    f"Shared network '{net_name}' must match root definition",
                )
            merged_networks[net_name] = net_cfg

        merged_doc = {
            "networks": merged_networks,
            "services": copy.deepcopy(self.services),
        }
        self.assertEqual(validate_compose_document(merged_doc, is_root=True), [])


class TestIntelQuickSyncOverride(unittest.TestCase):
    """Validates compose.intel-quicksync.yml hardware transcoding override."""

    def setUp(self) -> None:
        self.doc = _load_yaml(QUICKSYNC_COMPOSE_PATH)
        self.services: dict[str, dict[str, Any]] = self.doc["services"]

    def _merge_with_base_jellyfin(self) -> dict[str, Any]:
        base_doc = _load_yaml(MEDIA_COMPOSE_PATH)
        merged_jellyfin = copy.deepcopy(base_doc["services"]["jellyfin"])
        override = self.services["jellyfin"]
        for key, value in override.items():
            if isinstance(value, list) and isinstance(merged_jellyfin.get(key), list):
                merged_jellyfin[key] = [*merged_jellyfin[key], *value]
            elif isinstance(value, dict) and isinstance(merged_jellyfin.get(key), dict):
                merged_jellyfin[key] = {**merged_jellyfin[key], **value}
            else:
                merged_jellyfin[key] = copy.deepcopy(value)
        return {
            "networks": base_doc["networks"],
            "services": {"jellyfin": merged_jellyfin},
        }

    def test_overrides_only_jellyfin_with_dri_without_duplicating_lists(self) -> None:
        self.assertEqual(set(self.services.keys()), {"jellyfin"})
        jellyfin = self.services["jellyfin"]
        self.assertIn("/dev/dri:/dev/dri", jellyfin.get("devices", []))
        self.assertIsNot(jellyfin.get("privileged"), True)
        self.assertTrue(jellyfin.get("group_add"), "Expected render/video group_add entries")
        # List fields inherited from stacks/media/compose.yml must not be duplicated
        self.assertNotIn("security_opt", jellyfin)
        self.assertNotIn("cap_drop", jellyfin)
        self.assertNotIn("profiles", jellyfin)

    def test_merged_jellyfin_service_remains_compliant(self) -> None:
        merged_doc = self._merge_with_base_jellyfin()
        jellyfin = merged_doc["services"]["jellyfin"]
        self.assertEqual(jellyfin.get("user"), "${MEDIA_UID:-10002}:${MEDIA_GID:-10002}")
        self.assertEqual(jellyfin.get("cap_drop"), ["ALL"])
        self.assertEqual(jellyfin.get("security_opt"), ["no-new-privileges:true"])
        self.assertEqual(validate_compose_document(merged_doc, is_root=False), [])


class TestRecyclarrConfig(unittest.TestCase):
    """Validates stacks/media/recyclarr/recyclarr.yml 4K Wi-Fi profile."""

    def setUp(self) -> None:
        self.doc = _load_recyclarr(RECYCLARR_CONFIG_PATH)

    def test_gitkeep_removed_and_config_present(self) -> None:
        self.assertTrue(RECYCLARR_CONFIG_PATH.is_file())
        self.assertFalse((RECYCLARR_DIR / ".gitkeep").exists())

    def test_radarr_instance_uses_env_var_api_key(self) -> None:
        self.assertIn("radarr", self.doc)
        instances = self.doc["radarr"]
        self.assertIsInstance(instances, dict)
        self.assertEqual(len(instances), 1)

        instance = next(iter(instances.values()))
        self.assertEqual(instance.get("base_url"), "http://radarr:7878")
        api_key = instance.get("api_key")
        self.assertIsInstance(api_key, _RecyclarrEnvVar)
        self.assertEqual(api_key.name, "RADARR_API_KEY")

        qdef = instance.get("quality_definition", {})
        self.assertEqual(qdef.get("type"), "movie")
        self.assertLessEqual(qdef.get("preferred_ratio", 1.0), 0.5)

    def test_4k_wifi_quality_profile_disables_remuxes_and_prefers_2160p_web(self) -> None:
        instance = next(iter(self.doc["radarr"].values()))
        profiles = instance.get("quality_profiles", [])
        wifi_profiles = [p for p in profiles if p.get("name") == "4K Wi-Fi"]
        self.assertEqual(len(wifi_profiles), 1)
        profile = wifi_profiles[0]

        self.assertIs(profile["upgrade"]["allowed"], True)
        self.assertEqual(profile["upgrade"]["until_quality"], "WEB 2160p")

        qualities_by_name = {q["name"]: q for q in profile["qualities"]}
        self.assertIn("WEB 2160p", qualities_by_name)
        self.assertIn("WEBDL-2160p", qualities_by_name["WEB 2160p"].get("qualities", []))
        self.assertIs(qualities_by_name["Remux-2160p"].get("enabled"), False)
        self.assertIs(qualities_by_name["Remux-1080p"].get("enabled"), False)

    def test_custom_formats_reject_av1_and_remuxes_and_prefer_ac3_eac3(self) -> None:
        instance = next(iter(self.doc["radarr"].values()))
        custom_formats = instance.get("custom_formats", [])
        self.assertTrue(custom_formats)

        scores: dict[str, int] = {}
        for block in custom_formats:
            targets = block.get("assign_scores_to", [])
            self.assertEqual(len(targets), 1)
            self.assertEqual(targets[0].get("name"), "4K Wi-Fi")
            score = targets[0]["score"]
            for trash_id in block.get("trash_ids", []):
                self.assertRegex(trash_id, TRASH_ID_RE)
                scores[trash_id] = score

        # Reject AV1, BR-DISK, and Remux tiers
        self.assertLessEqual(scores["cae4ca30163749b891686f95532519bd"], -10000)  # AV1
        self.assertLessEqual(scores["ed38b889b31be83fda192888e2286d83"], -10000)  # BR-DISK
        self.assertLessEqual(scores["3a3ff47579026e76d6504ebea39390de"], -10000)  # Remux Tier 01
        self.assertLessEqual(scores["9f98181fe5a3fbeb0cc29340da2a468a"], -10000)  # Remux Tier 02
        self.assertLessEqual(scores["8baaf0b3142bf4d94c42a724f034e27a"], -10000)  # Remux Tier 03

        # Prefer standard AC3 / EAC3 audio
        self.assertGreater(scores["185f1dd7264c4562b9022d963ac37424"], 0)  # DD+
        self.assertGreater(scores["1af239278386be2919e1bcee0bde047e"], 0)  # DD+ Atmos
        self.assertGreater(scores["69aa1e159f97d860440b04cd6d590c4f"], 0)  # DD

        # Deprioritize lossless TrueHD / DTS-HD MA
        self.assertLess(scores["496f355514737f7d83bf7aa4d24f8169"], 0)  # TrueHD ATMOS
        self.assertLess(scores["3cafb66171b47f226146a0770576870f"], 0)  # TrueHD
        self.assertLess(scores["dcf3ec6938fa32445f590a4da84256cd"], 0)  # DTS-HD MA


if __name__ == "__main__":
    unittest.main()

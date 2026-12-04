from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from pydantic import ValidationError

from smart_home_mcp.config import ActionConfig, GatewayConfig, Runtime, checked_url


READ_TOKEN = "read-credential-" + "r" * 32
CONTROL_TOKEN = "control-credential-" + "c" * 32
HA_TOKEN = "upstream-ha-credential-" + "h" * 32


def action(**updates) -> dict:
    return {"label": "Coffee off", "domain": "switch", "service": "turn_off",
            "entity_id": "switch.coffee", **updates}


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.env = {"SMART_HOME_MCP_TOKEN": READ_TOKEN, "SMART_HOME_HA_TOKEN": HA_TOKEN,
                    "SMART_HOME_MCP_STATE_DIR": str(self.root / "state")}

    def configuration(self, data: dict) -> dict:
        path = self.root / "gateway.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return {**self.env, "SMART_HOME_MCP_CONFIG": str(path)}

    def test_default_is_read_only_without_ledger_actions_or_secrets_in_repr(self) -> None:
        runtime = Runtime.from_env(self.env)
        self.assertFalse(runtime.config.enable_actions)
        self.assertEqual(runtime.config.actions, {})
        coffee_entities = {
            "switch.kofemashina", "sensor.kofemashina_potrebliaemaia_moshchnost",
            "sensor.kofemashina_potreblenie_toka", "sensor.kofemashina_tekushchee_napriazhenie",
        }
        self.assertEqual(set(runtime.config.read_entities), coffee_entities)
        self.assertTrue(all(runtime.config.can_read(entity) for entity in coffee_entities))
        for entity in ("sensor.other_power", "binary_sensor.presence", "switch.other_device",
                       "light.room", "media_player.room", "person.owner", "camera.private"):
            with self.subTest(entity=entity):
                self.assertFalse(runtime.config.can_read(entity))
        self.assertNotIn(READ_TOKEN, repr(runtime))
        self.assertNotIn(HA_TOKEN, repr(runtime))

    def test_deployment_example_keeps_initial_exact_read_scope_and_empty_actions(self) -> None:
        example = Path(__file__).resolve().parents[2] / "deploy" / "smart-home-mcp.settings.example.json"
        config = GatewayConfig.model_validate_json(example.read_text(encoding="utf-8"))
        self.assertEqual(config.read_entities, GatewayConfig().read_entities)
        self.assertFalse(config.enable_actions)
        self.assertEqual(config.actions, {})

    def test_read_patterns_remain_domain_qualified(self) -> None:
        for value in ("*", "*.coffee", "sensor.x?", "sensor.x/../../secret", "sensor.[abc]", "sensor."):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    GatewayConfig(read_entities=[value])
        config = GatewayConfig(read_entities=["sensor.coffee_*", "switch.coffee"])
        self.assertTrue(config.can_read("sensor.coffee_power"))
        self.assertFalse(config.can_read("sensor.other"))
        self.assertFalse(config.can_read("switch.coffee_extra"))

    def test_unknown_config_keys_fail_without_echoing_input(self) -> None:
        env = self.configuration({"unknown_setting": READ_TOKEN})
        with self.assertRaises(ValueError) as failure:
            Runtime.from_env(env)
        self.assertNotIn(READ_TOKEN, str(failure.exception))
        self.assertEqual(str(failure.exception), "Invalid smart-home gateway configuration file")

    def test_missing_short_whitespace_and_reused_credentials_fail(self) -> None:
        invalid = [
            {"SMART_HOME_MCP_TOKEN": ""},
            {"SMART_HOME_MCP_TOKEN": "short"},
            {"SMART_HOME_HA_TOKEN": ""},
            {"SMART_HOME_HA_TOKEN": READ_TOKEN},
            {"SMART_HOME_MCP_CONTROL_TOKEN": READ_TOKEN},
            {"SMART_HOME_MCP_CONTROL_TOKEN": HA_TOKEN},
            {"SMART_HOME_MCP_CONTROL_TOKEN": "short"},
            {"SMART_HOME_MCP_TOKEN": READ_TOKEN + "\n"},
            {"SMART_HOME_HA_TOKEN": HA_TOKEN + " "},
        ]
        for update in invalid:
            with self.subTest(keys=list(update)):
                with self.assertRaises(ValueError):
                    Runtime.from_env({**self.env, **update})

    def test_enabled_actions_need_explicit_allowlist_and_separate_control_secret(self) -> None:
        with self.assertRaises(ValidationError):
            GatewayConfig(enable_actions=True)
        env = self.configuration({"enable_actions": True, "read_entities": ["switch.coffee"],
                                  "actions": {"coffee-off": action()}})
        with self.assertRaises(ValueError):
            Runtime.from_env(env)
        runtime = Runtime.from_env({**env, "SMART_HOME_MCP_CONTROL_TOKEN": CONTROL_TOKEN})
        self.assertEqual(runtime.control_token, CONTROL_TOKEN)
        self.assertEqual(runtime.config.actions["coffee-off"].expected_state, "off")

    def test_on_off_expected_state_is_derived_and_conflicting_config_is_rejected(self) -> None:
        self.assertEqual(ActionConfig(**action()).expected_state, "off")
        self.assertEqual(ActionConfig(**action(service="turn_on")).expected_state, "on")
        for service, wrong_state in (("turn_on", "off"), ("turn_off", "on"), ("turn_off", "anything")):
            with self.subTest(service=service, wrong_state=wrong_state):
                with self.assertRaises(ValidationError):
                    ActionConfig(**action(service=service, expected_state=wrong_state))

    def test_actions_cannot_choose_arbitrary_domain_data_or_unreadable_target(self) -> None:
        invalid = [action(domain="shell_command", service="run"),
                   action(domain="script", service="turn_on", entity_id="script.private"),
                   action(entity_id="light.coffee"),
                   action(data={"entity_id": "switch.unlisted"}),
                   action(data={"url": "https://example.invalid/command"}),
                   action(service="toggle")]
        for data in invalid:
            with self.subTest(data=data):
                with self.assertRaises(ValidationError):
                    ActionConfig(**data)
        with self.assertRaises(ValidationError):
            GatewayConfig(read_entities=["sensor.*"], actions={"coffee-off": action()})

    def test_playback_expected_state_cannot_suppress_the_opposite_action(self) -> None:
        base = {"label": "Player", "domain": "media_player", "entity_id": "media_player.room"}
        for service, target, opposite in (("media_play", "playing", "paused"),
                                          ("media_pause", "paused", "playing")):
            with self.subTest(service=service):
                # Explicit postconditions are optional; without one the action
                # still reports dispatch, not an invented state confirmation.
                self.assertIsNone(ActionConfig(**base, service=service).expected_state)
                self.assertEqual(ActionConfig(**base, service=service, expected_state=target).expected_state, target)
                for invalid in (opposite, "unavailable", "unknown"):
                    with self.assertRaises(ValidationError):
                        ActionConfig(**base, service=service, expected_state=invalid)

    def test_fixed_volume_is_bounded_and_no_extra_fields_are_allowed(self) -> None:
        base = {"label": "Volume", "domain": "media_player", "service": "volume_set", "entity_id": "media_player.room"}
        self.assertEqual(ActionConfig(**base, data={"volume_level": 0.3}).data, {"volume_level": 0.3})
        for data in ({"volume_level": True}, {"volume_level": -0.1}, {"volume_level": 1.1},
                     {"volume_level": float("nan")}, {"volume_level": 0.5, "entity_id": "media_player.other"}):
            with self.subTest(data=data):
                with self.assertRaises(ValidationError):
                    ActionConfig(**base, data=data)
        # A player being "playing" does not establish a requested volume;
        # a state-only no-op check must never suppress a volume command.
        with self.assertRaises(ValidationError):
            ActionConfig(**base, data={"volume_level": 0.3}, expected_state="playing")

    def test_upstream_services_cannot_reuse_gateway_auth(self) -> None:
        env = self.configuration({"services": {"panel": {"label": "Panel", "url_env": "SMART_HOME_PANEL_URL",
                                                            "token_env": "SMART_HOME_PANEL_TOKEN"}}})
        with self.assertRaises(ValueError):
            Runtime.from_env({**env, "SMART_HOME_PANEL_URL": "http://panel.internal/health",
                              "SMART_HOME_PANEL_TOKEN": READ_TOKEN})
        with self.assertRaises(ValueError):
            Runtime.from_env({**env, "SMART_HOME_PANEL_URL": "http://panel.internal/health"})
        # A service without a configured URL stays visibly not configured;
        # no unrelated credential is required at startup for that service.
        self.assertIn("panel", Runtime.from_env(env).config.services)

    def test_urls_have_explicit_origins_and_public_transport_requires_https_mcp(self) -> None:
        for url in ("ftp://example.invalid", "https://user:pass@example.invalid", "http://ha.invalid?token=x",
                    "http://ha.invalid#fragment", "http://ha.invalid:0", "http://ha.invalid:99999",
                    "http://ha.invalid/\n", "/relative"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    checked_url(url)
        with self.assertRaises(ValueError):
            Runtime.from_env({**self.env, "SMART_HOME_HA_URL": "http://ha.internal/api"})
        for url in ("http://home.example/mcp", "https://home.example/other"):
            with self.subTest(public_url=url):
                with self.assertRaises(ValueError):
                    Runtime.from_env({**self.env, "SMART_HOME_MCP_PUBLIC_URL": url})
        runtime = Runtime.from_env({**self.env, "SMART_HOME_MCP_PUBLIC_URL": "https://home.example:8443/mcp"})
        self.assertIn("home.example:8443", runtime.transport_hosts())
        self.assertEqual(runtime.transport_origins(), ["https://home.example:8443"])

    def test_state_directory_must_be_absolute(self) -> None:
        with self.assertRaises(ValueError):
            Runtime.from_env({**self.env, "SMART_HOME_MCP_STATE_DIR": "relative/state"})


if __name__ == "__main__":
    unittest.main()

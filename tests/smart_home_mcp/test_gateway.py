from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from smart_home_mcp.config import CoffeeConfig, GatewayConfig, HostConfig, Runtime
from smart_home_mcp.gateway import Gateway, InputError, window
from smart_home_mcp.ha import HAError


START = datetime(2026, 1, 1, 8, 30, tzinfo=timezone.utc)
END = START + timedelta(minutes=20)


def state(entity_id, value, minutes=0, **attributes):
    stamp = (START + timedelta(minutes=minutes)).isoformat()
    return {"entity_id": entity_id, "state": value, "last_updated": stamp, "last_changed": stamp,
            "attributes": attributes}


class FakeHA:
    def __init__(self):
        self.current = {}
        self.histories = {}
        self.statistics_result = {}
        self.calls = []
        self.closed = False

    async def states(self):
        self.calls.append(("states",))
        return list(self.current.values())

    async def state(self, entity_id):
        self.calls.append(("state", entity_id))
        return self.current.get(entity_id)

    async def history(self, entity_ids, start, end):
        self.calls.append(("history", entity_ids, start, end))
        return self.histories.get(start, [])

    async def statistics(self, entity_ids, start, end, period):
        self.calls.append(("statistics", entity_ids, start, end, period))
        return self.statistics_result

    async def close(self):
        self.closed = True


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.fake = FakeHA()
        coffee = CoffeeConfig(switch="switch.coffee", power="sensor.power", current="sensor.current", voltage="sensor.voltage")
        self.config = GatewayConfig(read_entities=["sensor.*", "switch.coffee"], coffee=coffee)
        self.runtime = Runtime(self.config, "http://ha.internal", "ha-test", "read-test" * 8,
                               state_dir=Path(self.directory.name))
        self.gateway = Gateway(self.runtime, self.fake)
        self.addAsyncCleanup(self.gateway.close)

    async def test_inventory_filters_by_allowlist_searches_names_and_paginates_stably(self):
        self.fake.current = {
            "sensor.z": state("sensor.z", "1", friendly_name="Кофемашина"),
            "sensor.a": state("sensor.a", "2", friendly_name="Кофе ток"),
            "person.private": state("person.private", "home", friendly_name="Кофе"),
            "sensor.other": state("sensor.other", "4", friendly_name="Humidity"),
        }
        first = await self.gateway.inventory("коф", limit=1)
        self.assertEqual(first["entities"][0]["entity_id"], "sensor.a")
        self.assertEqual(first["total_matches"], 2)
        self.assertEqual(first["next_offset"], 1)
        second = await self.gateway.inventory("коф", offset=1, limit=1)
        self.assertEqual(second["entities"][0]["entity_id"], "sensor.z")
        self.assertIsNone(second["next_offset"])

    async def test_exact_inventory_never_reads_bulk_or_unlisted_entities(self):
        self.fake.current = {
            "sensor.z": state("sensor.z", "1", friendly_name="Кофемашина"),
            "sensor.a": state("sensor.a", "2", friendly_name="Кофе ток"),
            "sensor.private": state("sensor.private", "4", friendly_name="Кофе"),
        }
        config = GatewayConfig(read_entities=["sensor.z", "sensor.a", "sensor.missing", "sensor.z"])
        other = Gateway(Runtime(config, "http://ha.internal", "ha", "r" * 32,
                        state_dir=Path(self.directory.name)), self.fake)
        self.addAsyncCleanup(other.close)
        result = await other.inventory("коф", offset=1, limit=1)
        self.assertEqual(result["total_matches"], 2)
        self.assertEqual([item["entity_id"] for item in result["entities"]], ["sensor.z"])
        self.assertCountEqual(self.fake.calls, [
            ("state", "sensor.z"), ("state", "sensor.a"), ("state", "sensor.missing"),
        ])

    async def test_projection_excludes_upstream_secrets_locations_and_nested_attributes(self):
        self.fake.current["sensor.power"] = state("sensor.power", "1000", friendly_name="Coffee",
            unit_of_measurement="W", token="do-not-return", latitude=55.0, entity_picture="http://private/",
            temperature={"secret": "do-not-return"})
        result = await self.gateway.states(["sensor.power", "sensor.missing"])
        attrs = result["entities"][0]["attributes"]
        self.assertEqual(attrs, {"friendly_name": "Coffee", "unit_of_measurement": "W", "temperature": None})
        self.assertNotIn("do-not-return", str(result))
        self.assertEqual(result["entities"][1]["availability"], "not_found")
        self.assertIsNone(result["entities"][1]["state"])

    async def test_unknown_state_remains_unavailable_and_not_zero(self):
        self.fake.current["sensor.power"] = state("sensor.power", "unavailable")
        result = await self.gateway.states(["sensor.power"])
        self.assertEqual(result["entities"][0]["state"], "unavailable")
        self.assertEqual(result["entities"][0]["availability"], "unavailable")

    async def test_invalid_or_disallowed_entities_never_reach_ha(self):
        for ids in ([], ["person.private"], ["sensor.power", "sensor.power"], ["sensor.x/../secret"],
                    [f"sensor.x_{i}" for i in range(21)]):
            with self.subTest(ids=ids):
                with self.assertRaises(InputError):
                    await self.gateway.states(ids)
        self.assertEqual(self.fake.calls, [])

    async def test_history_pagination_marks_every_partial_page_incomplete(self):
        self.fake.histories[START] = [[state("sensor.power", str(i), i) for i in range(3)]]
        first = await self.gateway.history(["sensor.power"], START.isoformat(), END.isoformat(), limit=2)
        self.assertEqual(len(first["samples"]), 2)
        self.assertEqual(first["total_samples"], 3)
        self.assertTrue(first["truncated"])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_offset"], 2)
        second = await self.gateway.history(["sensor.power"], START.isoformat(), END.isoformat(), offset=2, limit=2)
        self.assertEqual(len(second["samples"]), 1)
        self.assertTrue(second["truncated"])
        self.assertFalse(second["has_more"])
        self.assertIsNone(second["next_offset"])
        complete = await self.gateway.history(["sensor.power"], START.isoformat(), END.isoformat())
        self.assertFalse(complete["truncated"])

    async def test_history_orders_timestamps_by_instant_across_offsets(self):
        earlier = state("sensor.power", "1000")
        earlier["last_updated"] = "2026-01-01T11:30:00+03:00"
        later = state("sensor.power", "0", 10)
        self.fake.histories[START] = [[later, earlier]]
        result = await self.gateway.history(["sensor.power"], START.isoformat(), END.isoformat())
        self.assertEqual([row["state"] for row in result["samples"]], ["1000", "0"])

    async def test_history_returns_missing_entities_and_rejects_bad_timestamp(self):
        self.fake.histories[START] = [[state("sensor.power", "unknown")]]
        result = await self.gateway.history(["sensor.power", "sensor.current"], START.isoformat(), END.isoformat())
        self.assertEqual(result["missing_entities"], ["sensor.current"])
        self.assertEqual(result["samples"][0]["state"], "unknown")
        self.fake.histories[START] = [[{"entity_id": "sensor.power", "state": "1000", "last_updated": "bad"}]]
        with self.assertRaises((InputError, HAError)):
            await self.gateway.history(["sensor.power"], START.isoformat(), END.isoformat())

    async def test_statistics_bound_upstream_work_and_project_only_statistic_fields(self):
        long_start = START - timedelta(days=366)
        with self.assertRaises(InputError):
            await self.gateway.statistics(["sensor.power"], long_start.isoformat(), START.isoformat(), "5minute")
        self.assertEqual(self.fake.calls, [])
        self.fake.statistics_result = {"sensor.power": [{"start": START.timestamp() * 1000, "mean": 500,
                                                        "secret": "do-not-return", "url": "http://private/"}]}
        result = await self.gateway.statistics(["sensor.power"], START.isoformat(), END.isoformat())
        self.assertEqual(result["statistics"]["sensor.power"], [{"start": START.timestamp() * 1000, "mean": 500}])
        self.assertNotIn("do-not-return", str(result))

    async def test_coffee_compares_complete_windows_and_explicit_units(self):
        self.fake.current = {"sensor.power": state("sensor.power", "0", unit_of_measurement="W"),
                             "switch.coffee": state("switch.coffee", "off")}
        baseline = START - timedelta(hours=2)
        self.fake.histories[START] = [[state("sensor.power", "0")], [state("switch.coffee", "on")]]
        self.fake.histories[baseline] = [[{"entity_id": "sensor.power", "state": "1200", "last_updated": baseline.isoformat()}]]
        result = await self.gateway.coffee(START.isoformat(), END.isoformat(), baseline.isoformat(),
                                           (baseline + timedelta(minutes=20)).isoformat())
        self.assertEqual(result["requested_window"]["power"]["estimated_energy_wh"], 0)
        self.assertEqual(result["baseline_window"]["power"]["estimated_energy_wh"], 400)
        self.assertEqual(result["baseline_window"]["power"]["above_threshold_seconds"], 1200)
        self.assertEqual(result["requested_window"]["sample_counts"]["sensor.voltage"], 0)
        self.assertIn("assumed unchanged", result["requested_window"]["unit_source"])
        self.assertIsNone(self.gateway.ledger)
        self.assertFalse((Path(self.directory.name) / "actions.sqlite3").exists())

    async def test_coffee_missing_units_or_malformed_history_do_not_fabricate_estimate(self):
        self.fake.current["sensor.power"] = state("sensor.power", "1000")
        self.fake.histories[START] = [[state("sensor.power", "1000")]]
        result = await self.gateway.coffee(START.isoformat(), END.isoformat())
        self.assertFalse(result["requested_window"]["power"]["analysis_available"])
        self.assertNotIn("estimated_energy_wh", result["requested_window"]["power"])
        with self.assertRaises(InputError):
            await self.gateway.coffee(START.isoformat(), END.isoformat(), baseline_start=START.isoformat())

    async def test_overview_distinguishes_ha_failure_and_unconfigured_host_without_executing_probe(self):
        with patch.object(self.fake, "state", AsyncMock(side_effect=HAError("unavailable"))), \
             patch("smart_home_mcp.gateway.probe_services", AsyncMock(return_value=[])):
            result = await self.gateway.overview()
        self.assertEqual(result["home_assistant"], "unreachable_or_unauthorized")
        self.assertFalse(result["device_actions_enabled"])
        with self.assertRaises(InputError):
            await self.gateway.service("unknown")
        with self.assertRaises(InputError):
            await self.gateway.host("unknown")
        config = GatewayConfig(hosts={"ha-vps": HostConfig(label="HA", target_env="SMART_HOME_HOST",
                               key_file="/run/key", known_hosts_file="/run/hosts")})
        other = Gateway(Runtime(config, "http://ha.internal", "ha", "r" * 32,
                        state_dir=Path(self.directory.name)), self.fake)
        self.addAsyncCleanup(other.close)
        with patch("smart_home_mcp.gateway.run_host_probe", AsyncMock()) as probe:
            result = await other.host("ha-vps")
        self.assertEqual(result["status"], "not_configured")
        probe.assert_not_called()

    async def test_overview_does_not_probe_coffee_outside_read_scope(self):
        config = GatewayConfig(read_entities=["sensor.power"])
        other = Gateway(Runtime(config, "http://ha.internal", "ha", "r" * 32,
                        state_dir=Path(self.directory.name)), self.fake)
        self.addAsyncCleanup(other.close)
        with patch("smart_home_mcp.gateway.probe_services", AsyncMock(return_value=[])):
            result = await other.overview()
        self.assertEqual(result["home_assistant"], "not_checked_read_scope")
        self.assertEqual(self.fake.calls, [])

    def test_window_normalizes_offsets_and_rejects_naive_reverse_and_future_times(self):
        self.assertEqual(window("2026-01-01T11:30:00+03:00", "2026-01-01T11:50:00+03:00"), (START, END))
        future = datetime.now(timezone.utc) + timedelta(days=30)
        for a, b in (("2026-01-01T08:30:00", END.isoformat()), (END.isoformat(), START.isoformat()),
                     (START.isoformat(), (START + timedelta(days=8)).isoformat()),
                     (future.isoformat(), (future + timedelta(minutes=1)).isoformat())):
            with self.subTest(a=a, b=b):
                with self.assertRaises(InputError):
                    window(a, b)


if __name__ == "__main__":
    unittest.main()

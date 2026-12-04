from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from smart_home_mcp.actions import ActionError, ActionLedger
from smart_home_mcp.config import ActionConfig
from smart_home_mcp.ha import HADispatchUncertain, HAError


REQUEST_ID = "request-1234567890"


def reading(value, delta=-1):
    return {"entity_id": "switch.coffee", "state": value,
            "last_updated": (datetime.now(timezone.utc) + timedelta(seconds=delta)).isoformat()}


class FakeActionsHA:
    def __init__(self):
        self.current = reading("on")
        self.readings = []
        self.calls = []
        self.read_count = 0
        self.failure = None
        self.read_started = None
        self.release_read = None

    async def state(self, entity_id):
        self.read_count += 1
        if self.read_started is not None:
            self.read_started.set()
            await self.release_read.wait()
        if self.readings:
            return self.readings.pop(0)
        return self.current

    async def call_service(self, domain, service, data):
        self.calls.append((domain, service, data))
        if self.failure is not None:
            raise self.failure
        self.current = reading("off" if service == "turn_off" else "on", delta=0)


class ActionLedgerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state" / "actions.sqlite3"
        self.ledger = ActionLedger(self.path)
        self.fake = FakeActionsHA()
        self.action = ActionConfig(label="Coffee off", domain="switch", service="turn_off",
                                   entity_id="switch.coffee", expected_state="off")

    async def asyncTearDown(self):
        self.ledger.close()

    async def test_dispatch_and_fresh_confirmation_are_distinct_from_http_success(self):
        result = await self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["confirmed_state"], "off")
        self.assertFalse(result["retry_allowed"])
        self.assertEqual(self.fake.calls, [("switch", "turn_off", {"entity_id": "switch.coffee"})])

    async def test_already_satisfied_state_is_successful_noop(self):
        self.fake.current = reading("off")
        result = await self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake)
        self.assertEqual(result["status"], "already_satisfied")
        self.assertEqual(self.fake.calls, [])

    async def test_same_id_survives_restart_without_a_second_device_action(self):
        first = await self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake)
        self.ledger.close()
        self.ledger = ActionLedger(self.path)
        self.fake.current = reading("on")
        replay = await self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake)
        self.assertEqual(replay["status"], first["status"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.fake.calls), 1)

    async def test_conflicting_action_or_configuration_cannot_reuse_request_id(self):
        await self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake)
        turn_on = ActionConfig(label="Coffee on", domain="switch", service="turn_on",
                               entity_id="switch.coffee", expected_state="on")
        with self.assertRaises(ActionError):
            await self.ledger.execute("coffee-on", turn_on, REQUEST_ID, self.fake)
        self.assertEqual(len(self.fake.calls), 1)

    async def test_concurrent_same_request_dispatches_only_once(self):
        results = await asyncio.gather(
            self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake),
            self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake),
        )
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(sum(result["replayed"] for result in results), 1)

    async def test_intent_is_durable_before_io_and_pending_restart_never_retries(self):
        self.fake.read_started = asyncio.Event()
        self.fake.release_read = asyncio.Event()
        task = asyncio.create_task(self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake))
        await asyncio.wait_for(self.fake.read_started.wait(), timeout=1)
        with sqlite3.connect(self.path) as other:
            row = other.execute("SELECT result FROM actions WHERE request_id=?", (REQUEST_ID,)).fetchone()
        self.assertEqual(row, (None,))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.ledger.close()
        self.ledger = ActionLedger(self.path)
        result = await self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake)
        self.assertEqual(result["status"], "outcome_unknown")
        self.assertTrue(result["replayed"])
        self.assertFalse(result["retry_allowed"])
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.fake.read_count, 1)

    async def test_ambiguous_dispatch_is_recorded_sanitized_and_not_retried(self):
        self.fake.failure = HADispatchUncertain("private credential must never reach result")
        first = await self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake)
        self.assertEqual(first["status"], "outcome_unknown")
        self.assertNotIn("private credential", str(first))
        again = await self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake)
        self.assertTrue(again["replayed"])
        self.assertEqual(len(self.fake.calls), 1)

    async def test_stale_readback_is_skipped_until_fresh_confirmation(self):
        before = reading("on", delta=-60)
        stale = reading("off", delta=-120)
        fresh = reading("off", delta=1)
        self.fake.readings = [before, stale, fresh]
        with patch("smart_home_mcp.actions.CONFIRMATION_POLL_SECONDS", 0.001):
            result = await self.ledger.execute("coffee-off", self.action, REQUEST_ID, self.fake)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.fake.read_count, 3)

    async def test_stale_or_missing_timestamps_cannot_be_confirmed(self):
        for index, observed in enumerate((reading("off", delta=-120), {"state": "off"},
                                         {"state": "off", "last_updated": "2026-01-01T00:00:00"})):
            with self.subTest(observed=observed):
                fake = FakeActionsHA()
                fake.readings = [reading("on", delta=-60)] + [observed] * 100
                with patch("smart_home_mcp.actions.CONFIRMATION_TIMEOUT_SECONDS", 0.01), \
                     patch("smart_home_mcp.actions.CONFIRMATION_POLL_SECONDS", 0.001):
                    result = await self.ledger.execute("coffee-off", self.action, REQUEST_ID + str(index), fake)
                self.assertEqual(result["status"], "outcome_unknown")
                self.assertEqual(len(fake.calls), 1)

    async def test_invalid_request_ids_are_rejected_before_io(self):
        for request_id in ("short", "x" * 97, "valid-length-but/slash", "with spaces 123456789"):
            with self.subTest(request_id=request_id):
                with self.assertRaises(ActionError):
                    await self.ledger.execute("coffee-off", self.action, request_id, self.fake)
        self.assertEqual(self.fake.read_count, 0)
        self.assertEqual(self.fake.calls, [])

    def test_new_ledger_has_private_file_mode(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

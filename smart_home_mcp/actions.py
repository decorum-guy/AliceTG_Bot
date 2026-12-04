from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .config import ActionConfig

LOGGER = logging.getLogger(__name__)
CONFIRMATION_TIMEOUT_SECONDS = 6.0
CONFIRMATION_POLL_SECONDS = 0.25


def _state_timestamp(state: dict | None) -> datetime | None:
    try:
        stamp = datetime.fromisoformat((state or {}).get("last_updated", "").replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None and stamp.utcoffset() is not None else None
    except (ValueError, AttributeError, TypeError):
        return None


class ActionError(ValueError):
    pass


class ActionLedger:
    """Record intent before dispatch; an uncertain result is never auto-retried."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, timeout=2)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS actions (
            request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT,
            created_at TEXT NOT NULL
        )""")
        self.db.commit()
        self.lock = asyncio.Lock()

    def close(self):
        self.db.close()

    async def execute(self, action_id: str, action: ActionConfig, request_id: str, ha) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,96}", request_id):
            raise ActionError("request_id must be a unique 16–96 character identifier")
        digest = hashlib.sha256(json.dumps(
            {"id": action_id, "action": action.model_dump()}, sort_keys=True,
        ).encode()).hexdigest()
        async with self.lock:
            row = self.db.execute("SELECT digest,result FROM actions WHERE request_id=?", (request_id,)).fetchone()
            if row:
                if row[0] != digest:
                    raise ActionError("request_id was already used for a different action")
                result = json.loads(row[1]) if row[1] else {
                    "action_id": action_id, "status": "outcome_unknown", "retry_allowed": False,
                    "explanation": "A previous process recorded this request but did not record its result. Read the device state.",
                }
                return {**result, "replayed": True}
            if self.db.execute("SELECT COUNT(*) FROM actions").fetchone()[0] >= 10000:
                raise ActionError("Action ledger capacity reached; operator maintenance is required")
            with self.db:
                self.db.execute("INSERT INTO actions VALUES (?,?,NULL,?)", (
                    request_id, digest, datetime.now(timezone.utc).isoformat(),
                ))
            result = {"action_id": action_id, "observed_at": datetime.now(timezone.utc).isoformat(),
                      "retry_allowed": False, "replayed": False}
            try:
                before = await ha.state(action.entity_id)
                if action.expected_state is not None and before and before.get("state") == action.expected_state:
                    result.update(status="already_satisfied", confirmed_state=action.expected_state)
                else:
                    dispatched_at = datetime.now(timezone.utc)
                    before_stamp = _state_timestamp(before)
                    await ha.call_service(action.domain, action.service, {
                        **action.data, "entity_id": action.entity_id,
                    })
                    result["status"] = "dispatched"
                    if action.expected_state is not None:
                        # HTTP acknowledgement is not proof of device state.
                        result["status"] = "confirmation_pending"
                        async with asyncio.timeout(CONFIRMATION_TIMEOUT_SECONDS):
                            while True:
                                observed = await ha.state(action.entity_id)
                                observed_stamp = _state_timestamp(observed)
                                if (observed and observed.get("state") == action.expected_state
                                        and observed_stamp is not None and observed_stamp >= dispatched_at
                                        and (before_stamp is None or observed_stamp > before_stamp)):
                                    result.update(status="confirmed", confirmed_state=action.expected_state)
                                    break
                                await asyncio.sleep(CONFIRMATION_POLL_SECONDS)
            except Exception:
                # Includes ambiguous transport errors. Keep the durable request ID reserved.
                result["status"] = "outcome_unknown"
                result["explanation"] = "The outcome could not be confirmed. Read current state; do not retry automatically."
            with self.db:
                self.db.execute("UPDATE actions SET result=? WHERE request_id=?", (json.dumps(result), request_id))
            LOGGER.info("device_action action_id=%s outcome=%s", action_id, result["status"])
            return result

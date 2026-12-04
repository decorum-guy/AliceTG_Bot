from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from .actions import ActionLedger
from .analysis import summarize_power
from .config import Runtime, SAFE_ATTRIBUTES
from .ha import HAClient, HAError
from .hosts import run_host_probe
from .services import probe_service, probe_services


class InputError(ValueError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def window(start: str, end: str, *, max_days: int = 7) -> tuple[datetime, datetime]:
    try:
        a = datetime.fromisoformat(start.replace("Z", "+00:00"))
        b = datetime.fromisoformat(end.replace("Z", "+00:00"))
        if a.tzinfo is None or b.tzinfo is None or a.utcoffset() is None or b.utcoffset() is None:
            raise ValueError
        a, b = a.astimezone(timezone.utc), b.astimezone(timezone.utc)
        if not a < b or b - a > timedelta(days=max_days):
            raise ValueError
        if b > datetime.now(timezone.utc) + timedelta(minutes=2):
            raise ValueError
        return a, b
    except (ValueError, TypeError, OverflowError):
        raise InputError(f"Use timezone-aware ISO start/end, start < end, at most {max_days} days, no future window") from None


def clean_value(value: Any) -> Any:
    if isinstance(value, str):
        return value[:256]
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def clean_state(state: dict | None, entity_id: str, *, attributes: bool = True) -> dict:
    if state is None:
        return {"entity_id": entity_id, "availability": "not_found", "state": None}
    result = {"entity_id": entity_id, "state": clean_value(state.get("state")),
              "last_changed": clean_value(state.get("last_changed")),
              "last_updated": clean_value(state.get("last_updated"))}
    result["availability"] = "unavailable" if state.get("state") in {"unknown", "unavailable"} else "reported"
    if attributes:
        attrs = state.get("attributes", {})
        result["attributes"] = {key: clean_value(value) for key, value in attrs.items()
                                if key in SAFE_ATTRIBUTES} if isinstance(attrs, dict) else {}
    return result


def history_key(item: dict):
    try:
        stamp = datetime.fromisoformat((item.get("last_updated") or item.get("last_changed") or "").replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError
        return stamp.astimezone(timezone.utc), item["entity_id"]
    except (TypeError, ValueError, AttributeError):
        raise InputError("Recorded history contains an invalid timestamp; no samples were silently dropped") from None


class Gateway:
    def __init__(self, runtime: Runtime, ha=None):
        self.runtime = runtime
        self.config = runtime.config
        self.ha = ha if ha is not None else HAClient(runtime.ha_url, runtime.ha_token)
        self.ledger = ActionLedger(runtime.state_dir / "actions.sqlite3") if self.config.enable_actions else None

    async def close(self):
        await self.ha.close()
        if self.ledger:
            self.ledger.close()

    def entities(self, entity_ids: list[str], maximum: int = 8) -> list[str]:
        if not entity_ids or len(entity_ids) > maximum or len(set(entity_ids)) != len(entity_ids):
            raise InputError(f"Select between 1 and {maximum} distinct entity IDs")
        if any(not self.config.can_read(entity) for entity in entity_ids):
            raise InputError("An entity is invalid or outside the configured read allowlist")
        return entity_ids

    async def inventory(self, query: str = "", offset: int = 0, limit: int = 100) -> dict:
        if len(query) > 100 or not 1 <= limit <= 200 or not 0 <= offset <= 100000:
            raise InputError("Invalid query, offset or limit")
        patterns = self.config.read_entities
        if all("*" not in pattern for pattern in patterns):
            # An exact allowlist is also an upstream read boundary: do not
            # fetch every household state merely to discard forbidden ones.
            # Wildcard configurations explicitly opt in to bulk discovery.
            semaphore = asyncio.Semaphore(8)

            async def read_one(entity_id):
                async with semaphore:
                    return await self.ha.state(entity_id)

            values = await asyncio.gather(*(read_one(entity) for entity in dict.fromkeys(patterns)))
            raw = [value for value in values if value is not None]
        else:
            raw = await self.ha.states()
        states = []
        for item in raw:
            entity_id = item.get("entity_id", "")
            if not isinstance(entity_id, str) or not self.config.can_read(entity_id):
                continue
            safe = clean_state(item, entity_id)
            name = safe.get("attributes", {}).get("friendly_name") or ""
            if query.casefold() in f"{entity_id} {name}".casefold():
                states.append(safe)
        states.sort(key=lambda item: item["entity_id"])
        return {"source": "home_assistant_current_states", "observed_at": now_iso(),
                "entities": states[offset:offset + limit], "total_matches": len(states),
                "next_offset": offset + limit if offset + limit < len(states) else None}

    async def states(self, entity_ids: list[str]) -> dict:
        entity_ids = self.entities(entity_ids, maximum=20)
        values = await asyncio.gather(*(self.ha.state(entity) for entity in entity_ids))
        return {"source": "home_assistant_current_states", "observed_at": now_iso(),
                "entities": [clean_state(value, entity) for value, entity in zip(values, entity_ids)]}

    async def history(self, entity_ids: list[str], start: str, end: str, offset: int = 0, limit: int = 1000) -> dict:
        entity_ids = self.entities(entity_ids)
        a, b = window(start, end)
        if not 0 <= offset <= 100000 or not 1 <= limit <= 4000:
            raise InputError("Invalid history pagination")
        rows = await self.ha.history(entity_ids, a, b)
        flat = []
        for group in rows:
            for item in group:
                entity = item.get("entity_id", "")
                if entity not in entity_ids:
                    continue
                flat.append(clean_state(item, entity, attributes=False))
        # Stable ordering makes offset pagination deterministic for a fixed past interval.
        flat.sort(key=history_key)
        page = flat[offset:offset + limit]
        return {"source": "home_assistant_recorder_history", "observed_at": now_iso(),
                "start": a.isoformat(), "end": b.isoformat(), "samples": page,
                "total_samples": len(flat), "offset": offset,
                "truncated": offset > 0 or offset + limit < len(flat),
                "has_more": offset + limit < len(flat),
                "next_offset": offset + limit if offset + limit < len(flat) else None,
                "missing_entities": [entity for entity in entity_ids if not any(row["entity_id"] == entity for row in flat)],
                "notes": ["Empty history and unknown/unavailable are missing data, not zero.",
                          "Recorder retention and exclusions limit what can be recovered.",
                          "Fetch every page before calculating energy or comparing heating cycles."]}

    async def statistics(self, entity_ids: list[str], start: str, end: str, period: str = "hour") -> dict:
        self.entities(entity_ids)
        a, b = window(start, end, max_days=366)
        if period not in {"5minute", "hour", "day", "week", "month"}:
            raise InputError("Unsupported statistic period")
        # Bound row counts before asking HA to allocate a potentially large result.
        period_seconds = {"5minute": 300, "hour": 3600, "day": 86400, "week": 604800, "month": 2419200}[period]
        if ((b - a).total_seconds() / period_seconds + 2) * len(entity_ids) > 6000:
            raise InputError("Use a shorter window or coarser period (maximum 6000 statistic rows)")
        values = await self.ha.statistics(entity_ids, a, b, period)
        clean = {}
        for entity in entity_ids:
            rows = values.get(entity, [])
            clean[entity] = [{key: clean_value(value) for key, value in row.items()
                              if key in {"start", "end", "mean", "min", "max", "state", "sum", "change", "last_reset"}}
                             for row in rows if isinstance(row, dict)]
        return {"source": "home_assistant_recorder_statistics", "observed_at": now_iso(),
                "start": a.isoformat(), "end": b.isoformat(), "period": period, "statistics": clean,
                "timestamp_unit": "unix_milliseconds",
                "value_units": "units returned by Home Assistant (which may use current display units); gateway does not convert or assume W/Wh",
                "notes": ["Aggregated values cannot establish a particular short heating cycle.",
                          "An empty list does not mean zero; the entity may not have recorder statistics."]}

    async def coffee(self, start: str, end: str, baseline_start: str | None = None, baseline_end: str | None = None) -> dict:
        if (baseline_start is None) != (baseline_end is None):
            raise InputError("Supply both baseline_start and baseline_end")
        a, b = window(start, end)
        baseline = window(baseline_start, baseline_end) if baseline_start is not None else None
        coffee = self.config.coffee
        entities = self.entities([coffee.switch, coffee.power, coffee.current, coffee.voltage])
        current = await self.states(entities)
        power_state = next(item for item in current["entities"] if item["entity_id"] == coffee.power)
        unit = power_state.get("attributes", {}).get("unit_of_measurement")

        async def analyze(left, right):
            rows = await self.ha.history(entities, left, right)
            grouped = {entity: [] for entity in entities}
            for group in rows:
                for sample in group:
                    if sample.get("entity_id") in grouped:
                        grouped[sample["entity_id"]].append(sample)
            try:
                power = summarize_power(grouped[coffee.power], left, right, unit=unit or "", threshold_w=coffee.threshold_w)
            except ValueError:
                power = {"analysis_available": False,
                         "reason": "Power unit or history is unsuitable for a reliable estimate; inspect raw history.",
                         "reported_unit": clean_value(unit)}
            return {"start": left.isoformat(), "end": right.isoformat(), "power": power,
                    "sample_counts": {entity: len(samples) for entity, samples in grouped.items()},
                    "switch_changes": [clean_state(sample, coffee.switch, attributes=False)
                                       for sample in grouped[coffee.switch]][:200],
                    "switch_changes_truncated": len(grouped[coffee.switch]) > 200,
                    "unit_source": "current_entity_attributes; assumed unchanged over requested history"}

        result = {"source": "home_assistant_recorder_history", "observed_at": now_iso(),
                  "current": current, "requested_window": await analyze(a, b),
                  "threshold_w": coffee.threshold_w,
                  "interpretation": [
                      "The threshold is an operator-configured comparison threshold, not a sensor for the heater.",
                      "Power consumption does not prove boiler pressure, temperature or steam flow.",
                      "Timer-based warm-up notifications are not physical temperature measurements.",
                      "Energy is estimated from recorded electrical power, not a meter's certified energy counter.",
                      "Recorder gaps or stale device reporting may hide changes; compare with physical observations.",
                  ]}
        if baseline:
            result["baseline_window"] = await analyze(*baseline)
        return result

    async def overview(self) -> dict:
        ha_status = "not_checked_read_scope"
        if self.config.can_read(self.config.coffee.switch):
            ha_status = "reachable"
            try:
                state = await self.ha.state(self.config.coffee.switch)
                if state is None:
                    ha_status = "reachable_coffee_entity_missing"
            except HAError:
                ha_status = "unreachable_or_unauthorized"
        return {"observed_at": now_iso(), "gateway": "running", "home_assistant": ha_status,
                "services": await probe_services(self.config.services, self.runtime.environment),
                "hosts": [{"id": name, "label": value.label,
                           "status": "configured_not_probed" if self.runtime.environment.get(value.target_env) else "not_configured"}
                          for name, value in self.config.hosts.items()],
                "device_actions_enabled": self.config.enable_actions,
                "notes": ["Service health describes its endpoint; it does not prove every feature or physical device works."]}

    async def service(self, service_id: str) -> dict:
        if service_id not in self.config.services:
            raise InputError("Unknown configured service ID")
        return await probe_service(service_id, self.config.services[service_id], self.runtime.environment)

    async def host(self, host_id: str) -> dict:
        host = self.config.hosts.get(host_id)
        if host is None:
            raise InputError("Unknown configured host ID")
        target = self.runtime.environment.get(host.target_env, "")
        if not target:
            return {"id": host_id, "status": "not_configured", "observed_at": now_iso()}
        data = await run_host_probe(target=target, key_file=host.key_file, known_hosts_file=host.known_hosts_file)
        return {"id": host_id, "source": "restricted_ssh_probe", "observed_at": now_iso(), "snapshot": data}

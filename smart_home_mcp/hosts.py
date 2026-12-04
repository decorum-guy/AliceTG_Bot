"""Bounded, read-only host snapshots through a dedicated forced-command key.

Targets and credential paths are operator configuration, never MCP arguments.
The remote account must force ``/usr/local/bin/smart-home-probe``. This client
does not reuse interactive SSH configuration or an administrator's SSH agent.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import ipaddress
import json
import math
from pathlib import Path
import re
from typing import Any


MAX_OUTPUT_BYTES = 65_536
_UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,100}\.(?:service|socket|timer|target)\Z")
_ACTIVE_STATES = {"active", "reloading", "inactive", "failed", "activating", "deactivating", "maintenance", "refreshing", "unknown"}
_LOAD_STATES = {"loaded", "not-found", "bad-setting", "error", "merged", "masked", "stub", "unknown"}
_ERRORS = {"uptime_unavailable", "memory_unavailable", "disk_unavailable", "load_unavailable", "service_configuration_invalid", "service_status_unavailable"}


class HostProbeError(RuntimeError):
    """A stable, sanitized error safe to return to an MCP client."""


def validate_target(target: str) -> str:
    """Accept a DNS name or IP, optionally with a simple Unix account name."""
    if not isinstance(target, str) or not target or len(target) > 320 or not re.fullmatch(r"[A-Za-z0-9_.:@-]+", target):
        raise ValueError("Invalid host probe target")
    if target.count("@") > 1:
        raise ValueError("Invalid host probe target")
    if "@" in target:
        user, host = target.split("@", 1)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,31}", user):
            raise ValueError("Invalid host probe target")
    else:
        host = target
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in host.split(".")
        ):
            raise ValueError("Invalid host probe target") from None
    return target


def _credential_path(value: str) -> str:
    # OpenSSH parses UserKnownHostsFile as an option value; deliberately avoid
    # whitespace, quotes and percent-token expansion even though argv is safe.
    if not isinstance(value, str) or not re.fullmatch(r"/[A-Za-z0-9_./-]+", value):
        raise ValueError("Host probe credential paths must be simple absolute paths")
    if not Path(value).is_file():
        raise ValueError("Host probe credential file is unavailable")
    return value


def _number(value: Any, *, integer: bool = False) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HostProbeError("Host probe returned invalid data")
    if value < 0 or value > 2**70 or not math.isfinite(value):
        raise HostProbeError("Host probe returned invalid data")
    if integer and not isinstance(value, int):
        raise HostProbeError("Host probe returned invalid data")
    return value


def _sanitize(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload["schema_version"] != 1 or payload.get("platform") != "linux":
        raise HostProbeError("Host probe returned an unsupported response")
    observed_at = payload.get("observed_at")
    try:
        stamp = datetime.fromisoformat(observed_at)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError
    except (ValueError, TypeError):
        raise HostProbeError("Host probe returned invalid data") from None
    result: dict[str, Any] = {
        "schema_version": 1,
        "platform": "linux",
        "observed_at": stamp.isoformat(),
        "uptime_seconds": _number(payload.get("uptime_seconds")),
    }
    for key, fields in {
        "memory": ("total_bytes", "available_bytes"),
        "disk_root": ("total_bytes", "used_bytes", "free_bytes"),
        "load_average": ("one", "five", "fifteen"),
    }.items():
        value = payload.get(key)
        if value is None:
            result[key] = None
        elif isinstance(value, dict):
            result[key] = {field: _number(value.get(field), integer=key != "load_average") for field in fields}
        else:
            raise HostProbeError("Host probe returned invalid data")
    services = payload.get("services", [])
    if not isinstance(services, list) or len(services) > 32:
        raise HostProbeError("Host probe returned invalid data")
    result["services"] = []
    for item in services:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not _UNIT.fullmatch(item["name"]):
            raise HostProbeError("Host probe returned invalid data")
        active = item.get("active_state", "unknown")
        loaded = item.get("load_state", "unknown")
        if not isinstance(active, str) or active not in _ACTIVE_STATES or not isinstance(loaded, str) or loaded not in _LOAD_STATES:
            raise HostProbeError("Host probe returned invalid data")
        result["services"].append({"name": item["name"], "active_state": active, "load_state": loaded})
    errors = payload.get("errors", [])
    if not isinstance(errors, list) or any(not isinstance(item, str) or item not in _ERRORS for item in errors):
        raise HostProbeError("Host probe returned invalid data")
    result["errors"] = sorted(set(errors))
    return result


async def _read_limited(stream: asyncio.StreamReader) -> bytes:
    data = bytearray()
    while True:
        chunk = await stream.read(min(4096, MAX_OUTPUT_BYTES + 1 - len(data)))
        if not chunk:
            return bytes(data)
        data.extend(chunk)
        if len(data) > MAX_OUTPUT_BYTES:
            raise HostProbeError("Host probe response is too large")


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await asyncio.shield(process.wait())


async def run_host_probe(target: str, key_file: str, known_hosts_file: str, timeout_seconds: float = 10) -> dict[str, Any]:
    """Run exactly one forced read-only probe; never return target or stderr."""
    validate_target(target)
    key_file = _credential_path(key_file)
    known_hosts_file = _credential_path(known_hosts_file)
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 60:
        raise ValueError("Host probe timeout must be between zero and 60 seconds")
    command = [
        "/usr/bin/ssh", "-F", "/dev/null", "-T", "-x", "-a",
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
        "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
        "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
        "-o", "PermitLocalCommand=no", "-o", "ConnectionAttempts=1",
        "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", f"UserKnownHostsFile={known_hosts_file}",
        "-i", key_file, "--", target, "smart-home-probe",
    ]
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=MAX_OUTPUT_BYTES + 1,
            env={"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"},
        )
    except (OSError, ValueError):
        raise HostProbeError("Host probe could not start") from None
    try:
        async with asyncio.timeout(timeout_seconds):
            assert process.stdout is not None
            data = await _read_limited(process.stdout)
            code = await process.wait()
        if code != 0:
            raise HostProbeError("Host probe is unavailable")
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise HostProbeError("Host probe returned invalid data") from None
        return _sanitize(payload)
    except TimeoutError:
        raise HostProbeError("Host probe timed out") from None
    finally:
        await _stop(process)

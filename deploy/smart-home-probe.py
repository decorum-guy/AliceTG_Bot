#!/usr/bin/python3
"""Small forced-command Linux status probe. Does not require root at runtime.

Install root-owned as /usr/local/bin/smart-home-probe. Configure optional
systemd unit names in root-owned /etc/smart-home-probe.json. No command-line
arguments or SSH_ORIGINAL_COMMAND value are executed or parsed as commands.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys


CONFIG_PATH = Path("/etc/smart-home-probe.json")
UNIT_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,100}\.(?:service|socket|timer|target)\Z")
ACTIVE_STATES = {"active", "reloading", "inactive", "failed", "activating", "deactivating", "maintenance", "refreshing"}
LOAD_STATES = {"loaded", "not-found", "bad-setting", "error", "merged", "masked", "stub"}


def _read_services() -> list[str]:
    if not CONFIG_PATH.exists():
        return []
    info = CONFIG_PATH.stat()
    if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_size > 8192:
        raise ValueError("Invalid service configuration")
    with CONFIG_PATH.open("rb") as handle:
        document = json.loads(handle.read(8193))
    if not isinstance(document, dict) or set(document) != {"services"}:
        raise ValueError("Invalid service configuration")
    services = document["services"]
    if not isinstance(services, list) or len(services) > 32 or any(not isinstance(item, str) or not UNIT_PATTERN.fullmatch(item) for item in services):
        raise ValueError("Invalid service configuration")
    return sorted(set(services))


def _service(name: str) -> dict[str, str]:
    result = {"name": name, "active_state": "unknown", "load_state": "unknown"}
    try:
        child = subprocess.run(
            ["/usr/bin/systemctl", "show", "--no-pager", "--property=LoadState,ActiveState", "--", name],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=1, check=False, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "SYSTEMD_COLORS": "0"},
        )
        if child.returncode != 0 or len(child.stdout) > 2048:
            return result
        values = dict(line.split("=", 1) for line in child.stdout.decode("ascii").splitlines() if "=" in line)
        active, loaded = values.get("ActiveState"), values.get("LoadState")
        result["active_state"] = active if active in ACTIVE_STATES else "unknown"
        result["load_state"] = loaded if loaded in LOAD_STATES else "unknown"
    except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired):
        pass
    return result


def snapshot() -> dict:
    data: dict = {
        "schema_version": 1, "platform": "linux",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "uptime_seconds": None, "memory": None, "disk_root": None,
        "load_average": None, "services": [], "errors": [],
    }
    try:
        uptime = float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
        if not math.isfinite(uptime) or uptime < 0:
            raise ValueError
        data["uptime_seconds"] = uptime
    except (OSError, ValueError, IndexError):
        data["errors"].append("uptime_unavailable")
    try:
        memory = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            name, value = line.split(":", 1)
            if name in {"MemTotal", "MemAvailable"}:
                parts = value.split()
                if len(parts) != 2 or parts[1] != "kB" or int(parts[0]) < 0:
                    raise ValueError
                memory[name] = int(parts[0]) * 1024
        data["memory"] = {"total_bytes": memory["MemTotal"], "available_bytes": memory["MemAvailable"]}
    except (OSError, ValueError, KeyError):
        data["errors"].append("memory_unavailable")
    try:
        disk = shutil.disk_usage("/")
        data["disk_root"] = {"total_bytes": disk.total, "used_bytes": disk.used, "free_bytes": disk.free}
    except OSError:
        data["errors"].append("disk_unavailable")
    try:
        one, five, fifteen = os.getloadavg()
        if not all(math.isfinite(value) and value >= 0 for value in (one, five, fifteen)):
            raise ValueError
        data["load_average"] = {"one": one, "five": five, "fifteen": fifteen}
    except (OSError, ValueError):
        data["errors"].append("load_unavailable")
    try:
        for name in _read_services():
            data["services"].append(_service(name))
        if any(item["active_state"] == "unknown" for item in data["services"]):
            data["errors"].append("service_status_unavailable")
    except (OSError, ValueError, UnicodeError):
        data["errors"].append("service_configuration_invalid")
    return data


if __name__ == "__main__":
    # ForcedCommand ignores a caller's requested remote command; rejecting an
    # unexpected request also makes accidental interactive/admin use obvious.
    if len(sys.argv) != 1 or os.environ.get("SSH_ORIGINAL_COMMAND", "smart-home-probe") != "smart-home-probe":
        print('{"error":"unsupported_command"}')
        raise SystemExit(64)
    if not sys.platform.startswith("linux"):
        print('{"error":"unsupported_platform"}')
        raise SystemExit(69)
    print(json.dumps(snapshot(), ensure_ascii=True, allow_nan=False, separators=(",", ":")))

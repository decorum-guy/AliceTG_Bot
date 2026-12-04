from __future__ import annotations

import asyncio
import importlib.util
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from smart_home_mcp.hosts import HostProbeError, run_host_probe, validate_target


ROOT = Path(__file__).resolve().parents[2]
PROBE_PATH = ROOT / "deploy" / "smart-home-probe.py"
spec = importlib.util.spec_from_file_location("smart_home_deployment_probe", PROBE_PATH)
probe = importlib.util.module_from_spec(spec)
assert spec is not None and spec.loader is not None
spec.loader.exec_module(probe)


def payload() -> dict:
    return {
        "schema_version": 1,
        "platform": "linux",
        "observed_at": "2026-12-04T10:00:00+00:00",
        "uptime_seconds": 1234.5,
        "memory": {"total_bytes": 1000, "available_bytes": 500},
        "disk_root": {"total_bytes": 2000, "used_bytes": 400, "free_bytes": 1600},
        "load_average": {"one": 0.1, "five": 0.2, "fifteen": 0.3},
        "services": [{"name": "docker.service", "load_state": "loaded", "active_state": "active"}],
        "errors": [],
    }


class HostProbeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.key = str(Path(self.tmp.name) / "key")
        self.known_hosts = str(Path(self.tmp.name) / "known_hosts")
        Path(self.key).touch()
        Path(self.known_hosts).touch()
        self.original_spawn = asyncio.create_subprocess_exec
        self.children = []

    async def asyncTearDown(self) -> None:
        for child in self.children:
            if child.returncode is None:
                child.kill()
            await child.wait()
        self.tmp.cleanup()

    def fake_ssh(self, script: str):
        async def create(*command, **kwargs):
            self.command = command
            self.kwargs = kwargs
            child = await self.original_spawn(sys.executable, "-c", script, **kwargs)
            self.children.append(child)
            return child
        return patch("smart_home_mcp.hosts.asyncio.create_subprocess_exec", side_effect=create)

    async def test_real_subprocess_returns_only_approved_fields(self):
        data = payload()
        data["environment"] = {"SECRET": "must-not-escape"}
        data["memory"]["secret"] = "must-not-escape"
        data["services"][0]["exec_start"] = "must-not-escape"
        script = "print(" + repr(json.dumps(data)) + ")"
        with self.fake_ssh(script):
            result = await run_host_probe("smarthome-read@ha-vps", self.key, self.known_hosts)
        self.assertEqual(result["memory"], {"total_bytes": 1000, "available_bytes": 500})
        self.assertNotIn("must-not-escape", json.dumps(result))
        self.assertEqual(self.command[-3:], ("--", "smarthome-read@ha-vps", "smart-home-probe"))
        self.assertIn("StrictHostKeyChecking=yes", self.command)
        self.assertIn("IdentityAgent=none", self.command)
        self.assertIn("ClearAllForwardings=yes", self.command)
        self.assertIn("GlobalKnownHostsFile=/dev/null", self.command)
        self.assertEqual(self.command[:3], ("/usr/bin/ssh", "-F", "/dev/null"))
        self.assertEqual(self.kwargs["stderr"], asyncio.subprocess.DEVNULL)
        self.assertNotIn("SSH_AUTH_SOCK", self.kwargs["env"])

    async def test_timeout_kills_and_reaps_process(self):
        with self.fake_ssh("import time; time.sleep(30)"):
            with self.assertRaisesRegex(HostProbeError, "timed out"):
                await run_host_probe("ha-vps", self.key, self.known_hosts, 0.1)
        self.assertIsNotNone(self.children[0].returncode)

    async def test_output_overflow_kills_process(self):
        script = "import sys,time; sys.stdout.write('x'*70000); sys.stdout.flush(); time.sleep(30)"
        with self.fake_ssh(script):
            with self.assertRaisesRegex(HostProbeError, "too large"):
                await run_host_probe("ha-vps", self.key, self.known_hosts)
        self.assertIsNotNone(self.children[0].returncode)

    async def test_cancelled_request_reaps_process(self):
        with self.fake_ssh("import time; time.sleep(30)"):
            task = asyncio.create_task(run_host_probe("ha-vps", self.key, self.known_hosts))
            while not self.children:
                await asyncio.sleep(0.005)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNotNone(self.children[0].returncode)

    async def test_nonzero_exit_is_sanitized(self):
        with self.fake_ssh("import sys; sys.stderr.write('SECRET remote-address'); sys.exit(255)"):
            with self.assertRaisesRegex(HostProbeError, "^Host probe is unavailable$"):
                await run_host_probe("ha-vps", self.key, self.known_hosts)

    async def test_invalid_json_and_nonfinite_numbers_are_rejected(self):
        invalid = ["not-json", json.dumps({**payload(), "uptime_seconds": float("nan")}), json.dumps({**payload(), "uptime_seconds": 10**400}), json.dumps({**payload(), "observed_at": "2026-12-04T10:00:00"})]
        for document in invalid:
            with self.subTest(document=document[:80]), self.fake_ssh("print(" + repr(document) + ")"):
                with self.assertRaisesRegex(HostProbeError, "invalid data"):
                    await run_host_probe("ha-vps", self.key, self.known_hosts)

    async def test_validation_prevents_starting_a_process(self):
        with patch("smart_home_mcp.hosts.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            for target in ("-oProxyCommand=evil", "user@host;cmd", "ha-vps\ncommand", "user@host:22", "a@b@c", "fe80::1%bad\nthing"):
                with self.subTest(target=target), self.assertRaises(ValueError):
                    await run_host_probe(target, self.key, self.known_hosts)
            with self.assertRaises(ValueError):
                await run_host_probe("ha-vps", self.key, "/tmp/key %h")
            with self.assertRaises(ValueError):
                await run_host_probe("ha-vps", self.key, self.known_hosts, float("nan"))
            spawn.assert_not_awaited()


class RemoteProbeTests(unittest.TestCase):
    def test_only_simple_targets_are_accepted(self):
        for target in ("ha-vps", "probe@ha-vps", "192.0.2.1", "probe@2001:db8::1"):
            self.assertEqual(validate_target(target), target)

    def fake_config(self, value: object, *, owner: int = 0, mode: int = 0o644):
        path = Mock()
        path.exists.return_value = True
        path.stat.return_value = SimpleNamespace(st_uid=owner, st_mode=stat.S_IFREG | mode, st_size=100)
        path.open.return_value = io.BytesIO(json.dumps(value).encode())
        return patch.object(probe, "CONFIG_PATH", path)

    def test_root_owned_config_rejects_commands_and_writable_file(self):
        with self.fake_config({"services": ["docker.service", "ssh.service", "docker.service"]}):
            self.assertEqual(probe._read_services(), ["docker.service", "ssh.service"])
        for document, owner, mode in [
            ({"services": ["ssh.service; cat /secret"]}, 0, 0o644),
            ({"services": ["-exec.service"]}, 0, 0o644),
            ({"services": ["docker.service"], "command": "id"}, 0, 0o644),
            ({"services": ["docker.service"]}, 1000, 0o644),
            ({"services": ["docker.service"]}, 0, 0o666),
        ]:
            with self.fake_config(document, owner=owner, mode=mode), self.assertRaises(ValueError):
                probe._read_services()

    def test_systemd_uses_fixed_read_only_command(self):
        response = SimpleNamespace(returncode=0, stdout=b"LoadState=loaded\nActiveState=active\nSecret=must-not-escape\n")
        with patch.object(probe.subprocess, "run", return_value=response) as run:
            result = probe._service("docker.service")
        self.assertEqual(result, {"name": "docker.service", "load_state": "loaded", "active_state": "active"})
        self.assertEqual(run.call_args.args[0], ["/usr/bin/systemctl", "show", "--no-pager", "--property=LoadState,ActiveState", "--", "docker.service"])
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_forced_command_rejects_another_requested_command(self):
        result = subprocess.run([sys.executable, str(PROBE_PATH)], env={"SSH_ORIGINAL_COMMAND": "rm -rf /"}, capture_output=True, check=False)
        self.assertEqual(result.returncode, 64)
        self.assertEqual(json.loads(result.stdout), {"error": "unsupported_command"})

    def test_tunnel_dry_run_is_remote_only_and_fixed_loopback(self):
        script = ROOT / "scripts" / "install-smart-home-panel-tunnel.sh"
        result = subprocess.run(["bash", str(script), "--dry-run"], capture_output=True, text=True, check=True)
        self.assertIn("AllowTcpForwarding remote", result.stdout)
        self.assertIn("PermitListen 127.0.0.1:18787", result.stdout)
        self.assertIn("PermitOpen none", result.stdout)
        self.assertIn("MaxSessions 0", result.stdout)
        self.assertNotIn("0.0.0.0", result.stdout)


if __name__ == "__main__":
    unittest.main()

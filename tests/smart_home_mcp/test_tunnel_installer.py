from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "scripts" / "install-smart-home-panel-tunnel.ps1"


def hidden_launcher() -> str:
    source = INSTALLER.read_text(encoding="utf-8")
    match = re.search(r"(?ms)^\$hiddenLauncher = @'\r?\n(.*?)\r?\n'@", source)
    if match is None:
        raise AssertionError("Installer has no hidden launcher template")
    return match.group(1)


class TunnelInstallerContractTests(unittest.TestCase):
    def test_task_uses_console_free_host_checked_before_mutation(self):
        source = INSTALLER.read_text(encoding="utf-8")
        self.assertIn("$scriptHost = Join-Path $env:SystemRoot 'System32\\wscript.exe'", source)
        check = source.index("Test-Path -LiteralPath $scriptHost -PathType Leaf")
        self.assertLess(check, source.index("Stop-ScheduledTask"))
        self.assertLess(check, source.index("New-Item -ItemType Directory"))
        action = next(line for line in source.splitlines() if line.startswith("$action = "))
        self.assertIn("-Execute $scriptHost", action)
        self.assertIn("'//B //NoLogo \"' + $hiddenLauncherPath + '\"'", action)
        self.assertNotIn("-Execute $powershell", action)

    @unittest.skipUnless(os.name == "nt", "Windows Script Host is required")
    def test_generated_script_waits_for_hidden_process_and_quotes_spaced_paths(self):
        # Execute the real generated VBScript with only the process-spawning
        # object substituted. No SSH, PowerShell launcher or scheduled task runs.
        launcher = hidden_launcher()
        dependency = 'Set shell = CreateObject("WScript.Shell")'
        self.assertEqual(launcher.count(dependency), 1)
        launcher = launcher.replace(dependency, "Set shell = New RecordingShell")
        launcher += '''
Class RecordingShell
    Function ExpandEnvironmentStrings(value)
        If value <> "%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" Then WScript.Quit 91
        ExpandEnvironmentStrings = "C:\\Windows Fixture\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
    End Function
    Function Run(command, style, wait)
        ' //B suppresses Echo; the recorder uses the explicit cscript stream.
        WScript.StdOut.WriteLine CStr(style)
        WScript.StdOut.WriteLine CStr(wait)
        WScript.StdOut.WriteLine command
        Run = 7
    End Function
End Class
'''
        with tempfile.TemporaryDirectory(prefix="tunnel task fixture ") as directory:
            path = Path(directory) / "hidden launcher.vbs"
            path.write_text(launcher, encoding="utf-16")
            host = Path(os.environ["SystemRoot"]) / "System32" / "cscript.exe"
            result = subprocess.run(
                [str(host), "//B", "//NoLogo", str(path)],
                capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(result.returncode, 7, result.stderr)
            lines = result.stdout.splitlines()
            self.assertEqual(lines[:2], ["0", "True"])
            self.assertEqual(lines[2], (
                '"C:\\Windows Fixture\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
                '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned '
                f'-File "{Path(directory) / "run.ps1"}"'
            ))


if __name__ == "__main__":
    unittest.main()

#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess=$true)]
param(
    [Parameter(Mandatory=$true)][string]$VpsHost,
    [Parameter(Mandatory=$true)][string]$VerifiedKnownHostsFile,
    [switch]$Start
)
$ErrorActionPreference = 'Stop'

# Use the actual privately configured host name/IP, never an SSH config alias.
if ($VpsHost -notmatch '^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$' -or $VpsHost.Contains('..')) {
    throw 'VpsHost must be a DNS name or IPv4 address without a port, user, or options.'
}
$knownHostsSource = (Resolve-Path -LiteralPath $VerifiedKnownHostsFile).Path
if (-not (Test-Path -LiteralPath $knownHostsSource -PathType Leaf)) {
    throw 'Supply a verified known_hosts file. Automatic trust-on-first-use is disabled.'
}
if ((Get-Item -LiteralPath $knownHostsSource).Length -gt 65536) { throw 'known_hosts file is too large.' }
$ssh = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
$keygen = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh-keygen.exe'
$scriptHost = Join-Path $env:SystemRoot 'System32\wscript.exe'
if (-not (Test-Path -LiteralPath $ssh -PathType Leaf) -or -not (Test-Path -LiteralPath $keygen -PathType Leaf)) {
    throw 'Install the Windows OpenSSH Client optional feature before running this installer.'
}
if (-not (Test-Path -LiteralPath $scriptHost -PathType Leaf)) {
    throw 'Windows Script Host is required for the console-free tunnel task.'
}
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$root = Join-Path $env:LOCALAPPDATA 'SmartHomeMcpTunnel'
if ($root.Contains('"') -or $root.Contains('%') -or $root.Contains("`n") -or $root.Contains("`r")) { throw 'Unsupported local profile path.' }
$taskName = 'SmartHomeMcp-PanelTunnel'
$existingTask = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existingTask -and $existingTask.Principal.UserId -notin @($identity.Name, $identity.User.Value)) {
    throw 'The task name already belongs to a different Windows account.'
}
if (Test-Path -LiteralPath $root) {
    $existingRoot = Get-Item -LiteralPath $root -Force
    if (-not $existingRoot.PSIsContainer -or ($existingRoot.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Refusing a non-directory or reparse-point tunnel directory.'
    }
    foreach ($item in (Get-ChildItem -LiteralPath $root -Force)) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Refusing reparse points in the tunnel directory.' }
    }
}
if (-not $PSCmdlet.ShouldProcess($taskName, 'Create a dedicated SSH key and a logon task for the panel reverse tunnel')) { return }
if ($existingTask -and $existingTask.State -eq 'Running') { Stop-ScheduledTask -TaskName $taskName }
New-Item -ItemType Directory -Force -Path $root | Out-Null
# Unencrypted key is needed for unattended SSH; its file is readable only by
# this Windows account. The VPS independently restricts the key to one port.
$acl = New-Object Security.AccessControl.DirectorySecurity
$acl.SetAccessRuleProtection($true, $false)
$rule = New-Object Security.AccessControl.FileSystemAccessRule($identity.User, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
$acl.SetAccessRule($rule)
Set-Acl -LiteralPath $root -AclObject $acl
$keyPath = Join-Path $root 'id_ed25519'
$knownHosts = Join-Path $root 'known_hosts'
if ([IO.Path]::GetFullPath($knownHostsSource) -ne [IO.Path]::GetFullPath($knownHosts)) {
    Copy-Item -LiteralPath $knownHostsSource -Destination $knownHosts -Force
}
if (-not (Test-Path -LiteralPath $keyPath)) {
    # ProcessStartInfo preserves the empty passphrase with both Windows
    # PowerShell 5.1 and PowerShell 7 native argument passing.
    $keygenInfo = New-Object Diagnostics.ProcessStartInfo
    $keygenInfo.FileName = $keygen
    $keygenInfo.Arguments = '-q -t ed25519 -N "" -f "' + $keyPath + '" -C smart-home-panel-tunnel'
    $keygenInfo.UseShellExecute = $false
    $keygenProcess = [Diagnostics.Process]::Start($keygenInfo)
    $keygenProcess.WaitForExit()
    if ($keygenProcess.ExitCode -ne 0) { throw 'Dedicated SSH key generation failed.' }
}
if (-not (Test-Path -LiteralPath ($keyPath + '.pub'))) { throw 'Dedicated public key is missing.' }
# Check that the already-verified file contains a key for this exact host.
& $keygen -F $VpsHost -f $knownHosts | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'The verified known_hosts file has no entry for VpsHost.' }

$configuration = @{
    ssh = $ssh; host = $VpsHost; key = $keyPath; knownHosts = $knownHosts
}
$sshConfigurationPath = Join-Path $root 'ssh_config'
$configuration.sshConfiguration = $sshConfigurationPath
$sshConfiguration = @"
Host smart-home-panel-vps
    HostName $VpsHost
    User smart-home-panel-tunnel
    Port 22
    IdentityFile "$($keyPath.Replace('\', '/'))"
    UserKnownHostsFile "$($knownHosts.Replace('\', '/'))"
    GlobalKnownHostsFile NUL
    BatchMode yes
    IdentitiesOnly yes
    IdentityAgent none
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    StrictHostKeyChecking yes
    ForwardAgent no
    ForwardX11 no
    PermitLocalCommand no
    ExitOnForwardFailure yes
    ConnectTimeout 10
    ServerAliveInterval 20
    ServerAliveCountMax 3
    ConnectionAttempts 1
    LogLevel ERROR
    RemoteForward 127.0.0.1:18787 127.0.0.1:8787
"@
[IO.File]::WriteAllText($sshConfigurationPath, $sshConfiguration, (New-Object Text.UTF8Encoding($false)))
$configuration | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $root 'config.json') -Encoding UTF8
$launcher = @'
$ErrorActionPreference = 'Stop'
$config = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'config.json') -Raw | ConvertFrom-Json
if ($config.host -notmatch '^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$' -or $config.host.Contains('..')) { throw 'Invalid stored host.' }
foreach ($path in @($config.key, $config.knownHosts, $config.sshConfiguration)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf) -or $path.Contains('"') -or $path.Contains('%')) { throw 'Invalid credential file.' }
}
# -F uses only the installer-owned dedicated configuration, not the user's
# interactive SSH config. Quoted paths in that file also work with spaces.
$sshArgs = @('-F', $config.sshConfiguration, '-N', '-T', '-x', '-a', 'smart-home-panel-vps')
while ($true) {
    # Never write SSH stderr or connection identifiers into a shared log.
    try { & $config.ssh @sshArgs 2>$null | Out-Null } catch { }
    Start-Sleep -Seconds 10
}
'@
$launcherPath = Join-Path $root 'run.ps1'
$launcher | Set-Content -LiteralPath $launcherPath -Encoding UTF8
# An interactive task that directly starts powershell.exe can briefly expose
# its console before -WindowStyle Hidden is processed. WScript has no console
# and creates the PowerShell window hidden from its first frame. SSH inherits
# that hidden console; the wrapper waits so Task Scheduler owns the full task.
$hiddenLauncher = @'
Option Explicit
Dim shell, files, command
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
command = """" & shell.ExpandEnvironmentStrings("%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe") & """ -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File """ & files.BuildPath(files.GetParentFolderName(WScript.ScriptFullName), "run.ps1") & """"
WScript.Quit shell.Run(command, 0, True)
'@
$hiddenLauncherPath = Join-Path $root 'run-hidden.vbs'
# WScript supports UTF-16 with BOM, including a Windows profile with Cyrillic.
$hiddenLauncher | Set-Content -LiteralPath $hiddenLauncherPath -Encoding Unicode
# Also replace existing explicit file ACLs on an update; changing the parent
# DACL alone would not remove a previously broad explicit private-key grant.
foreach ($file in (Get-ChildItem -LiteralPath $root -File -Force)) {
    $fileAcl = New-Object Security.AccessControl.FileSecurity
    $fileAcl.SetAccessRuleProtection($true, $false)
    $fileRule = New-Object Security.AccessControl.FileSystemAccessRule($identity.User, 'FullControl', 'Allow')
    $fileAcl.SetAccessRule($fileRule)
    Set-Acl -LiteralPath $file.FullName -AclObject $fileAcl
}
$action = New-ScheduledTaskAction -Execute $scriptHost -Argument ('//B //NoLogo "' + $hiddenLauncherPath + '"') -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
$principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
if ($Start) { Start-ScheduledTask -TaskName $taskName }
Write-Output ('Created task: ' + $taskName)
Write-Output ('Install this PUBLIC key on the VPS: ' + $keyPath + '.pub')
Write-Output 'The task runs while this Windows user is logged in and reconnects after network loss.'
Write-Output 'It does not change panel routes, credentials, or the existing Control Center tunnel.'

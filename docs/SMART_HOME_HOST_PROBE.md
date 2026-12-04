# Private host and Samsung connectivity for Smart Home MCP

This document describes code delivered in the feature branch. It does not
claim that a key, account, tunnel, or probe has been installed on the actual
VPS or Samsung. The deploying agent must verify the live topology first.

## Linux host snapshot

`smart_home_mcp.hosts.run_host_probe` executes one SSH command:
`smart-home-probe`. It deliberately ignores interactive SSH configuration and
the SSH agent. Configure an actual resolvable host name or IP and the dedicated
probe account, not the existing administrator's `ha-vps` SSH alias.

The remote program is `deploy/smart-home-probe.py`. It reports:

- uptime and load averages;
- total/available RAM and total/used/free space on `/`;
- active/load states of explicitly listed systemd units;
- UTC observation time and stable error codes for missing metrics.

It does not read arbitrary paths, environment variables, process arguments,
application logs, Docker metadata, or credentials. In particular, do not add
the account to the `docker` group or mount the Docker socket. Docker daemon
availability and a specific container's readiness are different facts: use
the existing HTTP readiness checks to inspect HA and AliceTG themselves.

Install the file root-owned on a Linux host:

```bash
sudo install -o root -g root -m 755 deploy/smart-home-probe.py /usr/local/bin/smart-home-probe
```

Optionally create `/etc/smart-home-probe.json`, owned by root, mode `0644`.
Only this schema is accepted; use the unit names actually present on the host:

```json
{"services":["docker.service","ssh.service"]}
```

Use a new unprivileged account, for example `smart-home-probe`, with no sudo
rules and no supplementary privileged groups. The account needs a real shell
such as `/bin/sh` so SSH can invoke the forced command; a `nologin` shell would
also block the probe. Disable password authentication while allowing public-key
login; on a server with `UsePAM no`, a leading `!` account lock can also block
public keys, so use an unusable password hash (`*`) plus an explicit key-only
SSH policy rather than locking out the entire account. Install only the
dedicated public key into its `authorized_keys` with this prefix:

```text
restrict,command="/usr/local/bin/smart-home-probe" ssh-ed25519 <dedicated-public-key>
```

`restrict` disables PTY, TCP/Unix-socket forwarding, agent forwarding, X11, and
user startup commands for this key. The probe additionally rejects any
`SSH_ORIGINAL_COMMAND` other than exactly `smart-home-probe`. Do not reuse the
administrator's key or the existing `artem-cc-tunnel` account.

Generate the dedicated private key on the MCP host, protect it with filesystem
permissions, and mount it read-only into the MCP process together with a
verified `known_hosts` file. No real key is included in this repository. An
unattended key has no interactive passphrase; the forced command restriction
on the server is essential. The MCP client always enforces
`StrictHostKeyChecking=yes`, one connection attempt, bounded execution, and a
64 KiB output limit. It kills and reaps SSH on timeout, cancellation, or output
overflow, discards stderr, and returns only the documented snapshot fields.

Compare the server host-key fingerprint with an already trusted administrative
connection or provider console before adding it to the private `known_hosts`
file. `ssh-keyscan` alone is not identity verification. The supplied paths must
be absolute and use only letters, digits, `/`, `.`, `_`, and `-`; mount secrets
at simple paths such as `/run/secrets/probe_key` and
`/run/secrets/probe_known_hosts`.

Verify using the same account/key from the MCP runtime:

1. `smart-home-probe` returns JSON with `schema_version: 1`.
2. A request for any other command fails with `unsupported_command` and exit 64.
3. SSH shell, PTY, forwarding, and password access fail.
4. Host-key mismatch fails instead of prompting or silently replacing a key.
5. No field includes hostname, addresses, tokens, environment, or command lines.

The maximum number of configured systemd units is 32. Each systemd read is
bounded to one second; select a small useful set, normally 2–5 units, so a
degraded host can still answer within the MCP call's default 10-second budget.
The Linux probe does not run on the Windows Samsung.

## Samsung panel: reuse its existing HTTP health endpoints

Source verified against `decorum-guy/artem-control-center` main commit
`7ae580ed46d7f95076a97e9dd584a1644a6c1bf7`:

- [`GET /health/live`](https://github.com/decorum-guy/artem-control-center/blob/7ae580ed46d7f95076a97e9dd584a1644a6c1bf7/apps/panel-agent/src/panel_agent/main.py)
  returns `ok`, `service`, and `mode`.
- `GET /health/ready` returns the startup readiness plus integration-configuration
  flags. Startup that is incomplete or failed returns HTTP 503. `ok: true`
  confirms panel startup; it does not prove that every integration is healthy.

The panel handlers rely on the existing private network/loopback boundary and
do not require a separate Bearer token. Select only required fields such as
`ok`, `service`, `mode`, `reason`, `integrationsConfigured.homeAssistant`, and
`integrationsConfigured.alice`. Do not expose the whole panel API or forward
arbitrary paths through the public MCP endpoint.

The existing Control Center tunnel only forwards **Samsung → HA/AliceTG**.
It does not let the VPS reach Samsung's `127.0.0.1:8787`. The new tunnel in this
branch supplies that reverse path separately:

```text
VPS 127.0.0.1:18787 -> SSH connection initiated by Samsung -> Samsung 127.0.0.1:8787
```

### Install the dedicated reverse tunnel

1. On Samsung, enable the Windows OpenSSH Client optional feature and obtain a
   `known_hosts` file whose entry for the actual VPS host
   has been independently verified. With the Windows user that runs the panel,
   run `scripts/install-smart-home-panel-tunnel.ps1` with `-VpsHost` and
   `-VerifiedKnownHostsFile`. The script creates a distinct Ed25519 key under
   `%LOCALAPPDATA%\SmartHomeMcpTunnel`, protects that directory with the current
   user's ACL, and registers the `SmartHomeMcp-PanelTunnel` logon task. Use
   `-WhatIf` to inspect the intended task operation without creating files.
   Task registration may require an elevated PowerShell session for that same
   Windows account; no password is stored by this installer. Reinstallation
   refuses a task belonging to another user, rejects filesystem reparse points,
   and removes any pre-existing broad explicit ACL from the credential files.
   A running instance of this dedicated task is stopped before its files change;
   use `-Start` to resume it after updating.
   The task uses the built-in `wscript.exe` to start its PowerShell launcher
   hidden from creation, so logon and network reconnection do not open a console
   over the Samsung kiosk. The installer checks for this script host before
   stopping an existing task or changing files. Windows Script Host must also
   be permitted by the host's execution policy; a successful local smoke test
   does not replace checking the task on the intended Samsung account.
2. Copy only the generated `.pub` file to the VPS. From the repository there,
   inspect `bash scripts/install-smart-home-panel-tunnel.sh --dry-run`, then run
   `sudo bash scripts/install-smart-home-panel-tunnel.sh < samsung-key.pub`.
   The installer accepts exactly one Ed25519 public key, including Windows CRLF.
3. The server installer creates only `smart-home-panel-tunnel`, allowing remote
   TCP forwarding to `127.0.0.1:18787`. It rejects shell/session channels,
   PTY, local/Unix-socket forwarding, arbitrary listener ports, agent/X11,
   password authentication, and gateway binding. It validates `sshd -t` and the
   effective `sshd -T` restrictions before reloading SSH.
4. Start the task on Samsung (`Start-ScheduledTask SmartHomeMcp-PanelTunnel`),
   or rerun the installer with `-Start`. A separate generated SSH configuration
   uses strict host-key checking and the fixed reverse forward. The launcher
   restarts SSH after a disconnect. Existing interactive SSH configuration and
   existing Control Center tasks/accounts are not used.
5. On the VPS verify `127.0.0.1:18787` is listening only on loopback. Fetch
   `http://127.0.0.1:18787/health/live` and `/health/ready`; confirm the service is
   `artem-panel-agent` and the mode matches production. Point the configured MCP
   panel health source to this private address.

The tunnel is available while that Windows user is logged in and the Samsung
is awake and connected. The scheduled task survives ordinary network loss;
it cannot make a powered-off or sleeping Samsung reachable. The VPS still
hosts MCP independently, so HA data remains available when the panel is offline.

The VPS restriction controls the reverse listener address and port. SSH cannot
independently verify the destination on the client side; the trusted Samsung
launcher fixes that destination to its local panel. The SSH server also cannot
distinguish a static reverse forward from a reverse SOCKS listener on the same
permitted port. Protect the Samsung user
account and key accordingly. Any local VPS process able to reach loopback can
reach this forwarded panel endpoint, so it remains a private administrative
boundary, not a separate per-route HTTP authorization mechanism.

The SSH installer adds a managed include at the **end** of `sshd_config` and
keeps its Match policy in `/etc/ssh/smart-home-panel-tunnel.conf`. This avoids
putting a Match block before unrelated global SSH directives. On a validation
or reload error, it restores its changed main config, include, and key file.
If reload was attempted, it also reloads the restored configuration and reports
an error if that recovery cannot be confirmed. A lock prevents concurrent runs
of this installer; an intervening external edit to `sshd_config` causes a refusal
before overwriting it. The deploying agent must check the actual login policy
(`AllowUsers`, `AllowGroups`, `DenyUsers`, `DenyGroups`, and address-dependent
Match rules) and test the dedicated account from Samsung.
An empty dedicated account can remain after a failed first installation.
The existing Control Center tunnel policy is preserved.

### Revoke or rotate

Stop and unregister `SmartHomeMcp-PanelTunnel` on Samsung, then remove the
dedicated key from the dedicated server account. For full removal, remove the
marked `SMART HOME PANEL TUNNEL` block at the end of `sshd_config`, remove its
dedicated include, validate `sshd -t`, and reload SSH. Do not remove any
`ARTEM CONTROL CENTER` block. Rotate by generating a new dedicated key and
rerunning the installer with its public half; this replaces only the new
account's authorized key. Remove obsolete private keys from the Samsung.

## Verification performed in the development environment

Tests exercise the actual local subprocess lifecycle using controlled child
processes, including timeout/cancellation/overflow cleanup, command and host
validation, data filtering, and sanitized failures. The Linux probe's config
allowlist and fixed systemd command are tested. The SSH installer supports a
non-mutating dry run and Bash syntax checks.

Windows PowerShell/Task Scheduler, VPS sshd deployment, a real restricted key,
and the live Samsung tunnel require the deploying agent's verification on
those systems. They have not been executed against the user's infrastructure
by this change.

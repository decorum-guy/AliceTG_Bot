# Review and deployment handoff — 2026-12-04

## Scope

- Repository: `decorum-guy/AliceTG_Bot`.
- Feature branch: `codex/smart-home-mcp-plugin`.
- Original base: `d6011c0` (main, after iCloud-preserving edit PR #46).
- Companion repository inspected: `decorum-guy/artem-control-center`, main
  `7ae580ed46d7f95076a97e9dd584a1644a6c1bf7` for actual panel health routes.
- Implementation and tests are source work. No changes were made to production,
  device states, DNS, credentials, actual SSH configuration or installed plugins.

The main design/runbook is [SMART_HOME_MCP.md](SMART_HOME_MCP.md).
The restricted Linux probe and Samsung reverse-tunnel setup are documented in
[SMART_HOME_HOST_PROBE.md](SMART_HOME_HOST_PROBE.md).

## Evidence from this development environment

| Check | Result and boundary |
| --- | --- |
| Existing bot unit suite | **463 passed** in a separate environment installed from unchanged `requirements.txt` |
| Gateway clients/auth/data/control/package suite | **104 passed** locally before final publication; real local HTTP and WebSocket fake upstreams, real MCP client/transport, no household traffic |
| Unix socket permission tests | Local sandbox rejects creating AF_UNIX sockets with EPERM; these tests are retained, not skipped, for the Linux GitHub runner |
| Production-style MCP over Unix socket | Included for the Linux GitHub runner; same local AF_UNIX restriction prevents executing it here |
| Bash installer | Syntax checked; installation/reload not run on the household VPS |
| Windows installer | Parser check configured in CI; Task Scheduler and a live Windows tunnel remain deployment checks |
| Docker image | Build configured in CI; Docker is not installed in this development environment |
| Native private plugin | Manifest and deterministic archive construction tested; no real endpoint archive uploaded or installed |

`.github/workflows/smart-home-mcp.yml` runs the **complete gateway suite**,
including actual Unix socket tests, builds the isolated image and parses the
PowerShell installer. It has read-only repository permissions and no deployment
step. Read the actual run result before treating it as passed. Existing `CI`
continues to test the Telegram bot separately.

## Issues caught and fixed during implementation

- A bare `dict` return annotation initially produced unstructured MCP output.
  Real SDK transport tests caught it; tools now have explicit JSON object output.
- Opposite `expected_state` values could suppress an on/off action. Configuration
  now derives/validates the state. Volume changes do not use player state as proof.
- Read-back confirmation now rejects stale, missing and naive timestamps.
- A final history page is still marked partial when its offset is nonzero.
- History ordering compares absolute instants, not ISO strings with mixed offsets.
- Non-finite JSON health values are rejected instead of breaking serialization.
- Uvicorn's default UDS path changes permissions to 0666. The entry point instead
  prebinds a 0660 socket, rejects live listeners and refuses to delete regular files.
- The Caddy overlay adds GID 10001, and the runbook specifies key/config access
  permissions for the non-root gateway process.

## Next agent: integration review

1. Fetch the feature branch and current main. Review the diff and mergeability;
   check any newer changes in AliceTG_Bot and the Samsung panel repository.
2. Read the full design, host-probe instructions and both CI results. Confirm the
   new image/dependency lock remains isolated from aiogram's bot environment.
3. Confirm actual HA version, entity IDs, recorder inclusion/retention, power
   units and loopback mappings. Verify with read-only requests, not by switching
   on the coffee machine. Its reported lack of steam was not diagnosed here.
4. Inspect the actual Caddy Compose topology, host account policies, UID/GID
   permissions, DNS ownership and available hostname. Preserve existing routes
   and all current Compose overrides; do not broaden internal API exposure.
5. Review the two new SSH identities independently. The panel tunnel account
   permits only reverse listening at loopback port 18787. OpenSSH cannot enforce
   the client-side destination of a reverse forward; the trusted Windows launcher
   fixes it to local port 8787. Do not describe that as server-enforced destination
   authentication. Keep the existing Control Center tunnel unchanged.
6. If proceeding with installation under the owner's deployment instruction,
   create private credentials on the hosts, install the separate service and
   restricted probe/tunnel, validate Caddy and test read-only end-to-end access.
   Do not place real host addresses, credentials or generated plugin archives in Git.
7. Check `home_overview`, current coffee values, a short historical interval and
   a comparison against a known normal interval. Inspect missing/stale readings.
   Check panel reachability across a network reconnect and the gateway after
   restart. A logged-out/asleep Samsung is expected to be unavailable.
8. Build the private plugin only against the verified HTTPS endpoint, connect it
   to ChatGPT using its dedicated read key and perform an actual tool read. Archive
   creation alone is not a successful installed-plugin test.

Device control is optional and disabled in the example. If it is later enabled,
review the explicit action IDs and separate control credential, preserve the
SQLite state volume and verify a deliberately authorized action with fresh HA
read-back. Never use an appliance mutation as an automatic connectivity test.

## Remaining live checks

The installed versions/topology, full Docker/Caddy operation, real SSH access,
Samsung Task Scheduler, recorder coverage, account connection UI and actual
ChatGPT tool access require the intended hosts. No current household readings
are contained in this branch and no live connection success is claimed.

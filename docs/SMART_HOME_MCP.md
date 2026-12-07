# Artem Smart Home — private ChatGPT / Codex plugin

## Purpose and delivery state

This adds a separate service to AliceTG_Bot for on-demand access to the owner's
Home Assistant data, Samsung panel health and Linux host diagnostics. The first
use case is comparing the coffee machine's normal electrical warm-up with a
period in which no steam was observed. It does not infer a failed heating
element from a timer or automatically switch on an appliance for testing.

The gateway is deployed as a separate read-only service. Web ChatGPT uses
[GitHub OAuth and the remote endpoint](#cloud-chatgpt-oauth). The owner signed in,
and a model in ordinary Chat with Extra High read the coffee outlet through
`home_get_states` on 5 December 2026. The [desktop compatibility route](#4-verify-the-legacy-local-route)
still serves the installed Mac plug-in. Telegram Bot, iCloud, and Home Assistant
have their own runtimes. See the [original validation](SMART_HOME_MCP_REVIEW.md).

## Confirmed integration contracts

These are source-code facts, not observations of the running household:

| Source | Confirmed contract |
| --- | --- |
| `app/config.py` at the base commit | `switch.kofemashina`; power `sensor.kofemashina_potrebliaemaia_moshchnost`; current `sensor.kofemashina_potreblenie_toka`; voltage `sensor.kofemashina_tekushchee_napriazhenie` |
| Existing `docs/CONTROL_CENTER_PRIVATE_TUNNEL.md` | HA loopback `127.0.0.1:18123`; Alice loopback `127.0.0.1:18088`; existing Samsung connection forwards toward the VPS only |
| Existing bot health implementation and tests | `GET /health/ready` returns sanitized readiness, including HA and coffee timing helper status |
| [Panel agent source at `7ae580e`](https://github.com/decorum-guy/artem-control-center/blob/7ae580ed46d7f95076a97e9dd584a1644a6c1bf7/apps/panel-agent/src/panel_agent/main.py) | `GET /health/ready` reports startup readiness and configured integration flags; HTTP 503 while not ready |

The panel health route is private and has no bearer authentication of its own.
The gateway reaches it through a separately installed reverse SSH tunnel, not
by publishing the panel API. Its `integrationsConfigured` flags describe
configuration, not successful live requests to every integration.

## Deployment shape

The gateway runs in its own Docker Compose project on the Linux `ha-vps` host.
It uses host networking to reach existing loopback listeners, and serves MCP
only through a Unix socket in production. The existing Caddy container gets
read-only access to that socket through a dedicated named volume and publishes
one owner-controlled HTTPS hostname. It routes the exact legacy `/mcp` endpoint,
the exact OAuth-protected `/cloud/mcp` endpoint and the named OAuth routes.
The HA and bot internal routes are not added to Caddy.

Samsung makes an outbound reverse tunnel to `ha-vps`, producing this private
path: VPS `127.0.0.1:18787` → Samsung `127.0.0.1:8787`. It has its own key and
restricted server account. The existing Control Center tunnel remains as it is.
See [host and Samsung access](SMART_HOME_HOST_PROBE.md) for executable installers
and their precise SSH restrictions.

Linux host metrics use another dedicated key with a forced command,
`smart-home-probe`. That command returns uptime, load, memory, root disk usage
and an operator-defined set of systemd service states. There is no shell input,
arbitrary command tool, Docker socket mount or interactive administrator key.
Container application health is read through the configured health endpoints;
systemd `docker.service` being active does not prove a specific container works.

`restart: unless-stopped` restarts the gateway with Docker after a crash/reboot.
The gateway does not depend on the owner's Mac. A sleeping, disconnected or
powered-off Samsung still cannot answer requests; the gateway reports that
endpoint as unreachable. The Windows tunnel launcher reconnects while its
scheduled task is running; its default task starts at the configured user's login.

## Tools

| Tool | Implemented behavior |
| --- | --- |
| `home_overview` | HA reachability, registered service health, configured host probes and control availability |
| `home_find_entities` | Search readable HA entity IDs and names; paginated |
| `home_get_states` | Fresh HTTP reads of up to 20 entities with selected safe attributes |
| `home_get_history` | Detailed recorder changes for up to 8 entities, a maximum 7-day interval and bounded output pages |
| `home_get_statistics` | Recorder aggregates over WebSocket; 5-minute/hour/day/week/month periods, up to 366 days and 6000 estimated rows |
| `coffee_diagnostics` | Electrical history summary and optional baseline comparison, without a device mutation |
| `home_service_status` | A fixed server-configured health endpoint and explicitly selected scalar fields |
| `home_host_status` | A fixed configured Linux host's restricted diagnostic snapshot |

With `enable_actions: true`, two additional tools appear: `home_list_actions`
and `home_execute_action`. The latter requires a **different control token**.
Actions are fixed in the server configuration: the caller chooses an action ID,
not an HA service, URL, entity or free-form payload. Supported actions cover
switch/light/fan on/off and basic media controls with bounded fixed volume.
The initial configuration has an empty action allowlist and control disabled.
For this review and initial connection, use only coffee states/history; do not
switch the coffee machine. ASUS is excluded from configuration changes,
diagnostics and acceptance under the owner's current project instruction.

Actions record a request ID in SQLite before dispatch. Reusing the same ID
does not dispatch twice, including after process restart. An interrupted or
uncertain request remains reserved and returns `outcome_unknown`. Confirmed
on/off results require a fresh HA state timestamp after dispatch; HA and VPS
clocks must be synchronized. A fixed volume command reports dispatch without
claiming a verified volume change. No mutation is retried automatically.

## Data interpretation

All query intervals require ISO timestamps with an explicit UTC offset.
For example, the user's `11:30` in Moscow is
`2026-12-04T11:30:00+03:00`. Dates in examples are not actual sensor readings.

`observed_at` means when the gateway fetched data. `last_updated` comes from HA
and can be older for a sensor whose reported state has not changed. A switch
state, a warm-up timer and the machine's actual boiler temperature are distinct.

Coffee comparison returns peaks, the time-weighted mean, estimated Wh, recorded
interval coverage and episodes above a configurable power threshold. The
default **500 W is an analysis setting**, not a manufacturer specification or
proof that the heater is running. `unknown`, `unavailable`, NaN, missing history
and missing units are never silently replaced with zero.

Energy estimates hold each known power state until the next recorded event.
Coverage therefore measures recorded-state continuity, not independent proof
that the device reported continuously. The response includes maximum hold time
and warnings. When historical attributes are absent, power units are assumed
unchanged from the current entity metadata, and the response says so. The
calculation refuses truncated series and invalid timestamps.

Raw history pages include `offset`, `next_offset`, `has_more`, `total_samples`
and `truncated`. A last page with a nonzero offset is still partial. Fetch every
page before doing a separate calculation. A bounded upstream response that is
too large is rejected; it is not silently sampled. `coffee_diagnostics` computes
its aggregates from the complete bounded upstream response, not from a UI page.

Recorder retention and exclusions determine whether history exists. Aggregated
statistics may remain available after detailed changes expire, but hourly data
cannot reliably explain a particular twenty-minute warm-up. Electrical data
alone does not establish boiler pressure, steam flow or a mechanical diagnosis.

## Install after branch review

### 1. Prepare private configuration

Use the reviewed checkout. Keep private files outside Git, normally in
`/etc/smart-home-mcp`. Copy these templates:

- `deploy/smart-home-mcp.settings.example.json` → `settings.json`;
- `deploy/smart-home-mcp.env.example` → `runtime.env`.

For a new gateway set a random `SMART_HOME_MCP_TOKEN` of at least 32 characters
for the desktop compatibility route and a dedicated HA user token in
`SMART_HOME_HA_TOKEN`. These must differ from each other and from any control
token. Keep `SMART_HOME_MCP_CONTROL_TOKEN` empty and `enable_actions` false
for the read-only deployment. Do not copy the whole Telegram
bot environment into this service.

The defaults and example expose only the four exact coffee entities listed
above. Exact allowlists also limit inventory requests upstream: the gateway
does not fetch all household states to discover these four entities. An
explicit wildcard enables bulk discovery before filtering and therefore
requires a separate scope review. Add further exact IDs only after verifying
their purpose; do not add ASUS entities or routes to this initial connection.
If the coffee switch is outside the configured read scope, `home_overview`
reports HA as `not_checked_read_scope` without reading that switch. Additional
health services are configured with a stable ID,
`SMART_HOME_…` URL variable and explicit field projection. Optional upstream
credentials are separate variables and are never forwarded from the incoming
ChatGPT Authorization header.

Permission requirements for the image's UID/GID **10001:10001**:

| Private item | Suggested ownership and mode |
| --- | --- |
| `/etc/smart-home-mcp` | `root:10001`, `0750` |
| `settings.json` | `root:10001`, `0640` |
| `runtime.env` | `root:root`, `0600`; Docker reads it, not the application process |
| `ssh` subdirectory, if enabled | `10001:10001`, `0700` |
| restricted probe private key | `10001:10001`, `0600` |
| probe `known_hosts` | readable by UID 10001, not writable by unrelated users |

Install the host probe and optional Samsung reverse tunnel using
[SMART_HOME_HOST_PROBE.md](SMART_HOME_HOST_PROBE.md). Verify host keys through
an independently trusted channel; the scripts do not disable host verification.
Leave a missing integration unconfigured until its path and credentials exist.

### 2. Start the gateway

From the reviewed repository root on the Linux VPS:

```bash
docker compose --project-name artem-smart-home-mcp \
  -f deploy/compose.smart-home-mcp.yml up -d --build smart-home-mcp
docker compose --project-name artem-smart-home-mcp \
  -f deploy/compose.smart-home-mcp.yml ps
```

The Compose file does not use or recreate HA/bot services. It creates persistent
volumes `smart-home-mcp-state` and `smart-home-mcp-socket`. The gateway starts
before Caddy's external-volume attachment. The socket directory is `0770`,
the socket is explicitly `0660`, and the Caddy overlay adds supplementary GID
10001. Socket liveness does not certify upstream service health.

For non-container local development, create a separate Python environment,
install `requirements-smart-home-mcp.lock.txt`, supply the runtime variables
and run `python -m smart_home_mcp`. With no `SMART_HOME_MCP_SOCKET`, it binds
only `127.0.0.1:18089` (overridable port). Do not install these dependencies into
the existing bot environment: its aiogram/Pydantic constraints differ.

### 3. Connect existing Caddy

Review the actual Caddy Compose project and config before changing them.
Add `deploy/compose.caddy-smart-home-mcp.yml` to the existing project's complete
Compose file list, keeping its current overrides. This only mounts the dedicated
socket volume and adds GID 10001 to Caddy. Import the dedicated vhost from
`deploy/Caddyfile.smart-home-mcp.example` and set `SMART_HOME_MCP_DOMAIN` in
Caddy's environment to the actual DNS name. Set the matching
`SMART_HOME_MCP_PUBLIC_URL=https://<actual-dns-name>/mcp` for the gateway and
recreate only the gateway after changing its environment.

Validate Caddy's full resulting configuration before reload or recreation.
Keep the legacy `/mcp` endpoint and add only the exact paths listed in the OAuth
snippet for `/cloud/mcp`. The latter advertises OAuth discovery. MCP requests
still require a valid resource access token. Keep HA, Panel Agent and internal
routes private.

### 4. Verify the legacy local route

Mac plug-in 0.1.2 starts a local bridge and loads the gateway read token from
its protected local connection file. The bridge sends the token in the
Authorization header to `/mcp`. Use the legacy verification script for an
SDK smoke check against this endpoint when troubleshooting the Mac connection.

```bash
python scripts/build-smart-home-plugin.py \
  --url 'https://smart-home.example.invalid/mcp' \
  --output /private/path/artem-smart-home-legacy.zip
```

Replace the example URL locally and supply `SMART_HOME_MCP_TOKEN` through the
local secret environment. The script verifies TLS, discovers eight read-only
tools, calls `home_overview`, and generates a legacy API-key manifest without
the token. This archive documents the older direct bearer packaging. For a
new web ChatGPT connection, use the [OAuth setup](#cloud-chatgpt-oauth).

## Rollback and maintenance

To stop the new gateway, use `docker compose` with this standalone project and
`stop smart-home-mcp`. Remove only its dedicated Caddy vhost if appropriate.
Do not delete the state volume during a routine update or rollback: it keeps
OAuth grants and action idempotency records. HA remains the source of
household history.

Revoke the dedicated MCP token to disconnect clients, and revoke only the new
probe/tunnel keys if removing those components. The existing control-panel
tunnel, Telegram keys and Shortcut token are independent. There is no automatic
deployment from this branch or from the new CI workflow.

## Protocol references

- [HA REST history and state APIs](https://contributors.home-assistant.io/core/internals/rest-api/)
- [HA WebSocket protocol](https://contributors.home-assistant.io/core/internals/websocket-api/)
- [HA recorder statistics implementation](https://github.com/home-assistant/core/blob/dev/homeassistant/components/recorder/websocket_api.py)
- [Official MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
- [OpenAI MCP server guide](https://developers.openai.com/plugins/build/mcp-server)
- [OpenAI private plugin packages / fixed bearer tokens](https://developers.openai.com/plugins/build/plugins#fixed-bearer-tokens-and-api-keys)

## Cloud ChatGPT OAuth

The cloud connection uses streamable HTTP on the existing MCP origin at
`/cloud/mcp`. In web ChatGPT the owner signs in through GitHub. No fixed key
is entered in ChatGPT. FastMCP implements OAuth discovery, dynamic client registration,
consent, and S256 PKCE. GitHub authenticates the owner using a dedicated OAuth App
with the `read:user` scope. The service checks the owner's numeric GitHub account
ID. It signs tokens for the cloud endpoint and encrypts stored grants.

1. In GitHub Developer settings, register a dedicated OAuth App. Set its
   authorization callback to `/auth/callback` on the existing MCP origin.
   Copy its client ID and client secret into the protected VPS runtime
   configuration using the names in `deploy/smart-home-mcp.env.example`.
2. Fill in the owner's numeric GitHub account ID, separate random signing and
   Fernet keys, and leave gateway actions disabled. Back up the current
   gateway image and configuration before starting the candidate.
3. Validate the existing Caddy configuration with the exact OAuth routes added
   to the MCP site. Reload Caddy for that routing change. Verify the legacy MCP,
   protected-resource and authorization-server metadata, and the iPhone route.
4. In ChatGPT, configure a private remote MCP connection using the live URL
   directly and select OAuth with dynamic client registration. The documented
   callback-ID and stable ChatGPT callback URLs are allowed. The owner approves
   the connection and signs in to GitHub. From the web client, ask for the
   coffee outlet's current state and confirm a tool result in the conversation.
   Keep SDK calls and a visible model response as distinct evidence.

The runtime and signed grants are on VPS. Mac can be offline for a cloud
connection. To roll back, remove the OAuth route import, restore the previous
gateway runtime image/configuration, and leave the existing `/mcp` route in
place. Revoke the dedicated GitHub grant if it is retired.

To reproduce the installed desktop archive from its tracked 0.1.2 files:

```bash
python scripts/build-smart-home-private-archive.py --variant mac-0.1.2 --output artem-smart-home-mac-0.1.2.zip
```

The same helper can build an address-free 0.1.3 manifest example:

```bash
python scripts/build-smart-home-private-archive.py --variant cloud-example --output artem-smart-home-cloud-0.1.3.example.zip
```

The example URL is reserved for documentation. Enter the actual MCP URL in the
private connection form. Keep it and all credentials outside the ZIP.

### Proposed Samsung update grant

The update tools are disabled by default. After review, a dedicated VPS service
credential can connect them to the matching panel receipt API over the existing
Samsung loopback tunnel. The OAuth client must explicitly request
`samsung:install` in addition to `read:user`. The client defaults to read-only,
including when the additional scope is advertised.

The release tool returns the fixed Samsung main SHA and a stable request ID.
Request installation after an explicit user instruction. If the response is
lost or the connection is unavailable, read the receipt with the same ID. The
scheduled worker applies its ordinary exact-main, green-CI and lease checks.
An installed receipt requires the canonical updater's exact served SHA and
readiness check. The grant has no generic Home Assistant action.


For paired testing, use the gateway test environment with the panel FastAPI
requirements available. Point `PANEL_RECEIPTS_TEST_REPO` at the matching panel
checkout and add `apps/panel-agent/src` from that checkout to `PYTHONPATH`.
Then run `python -m unittest discover -s tests/smart_home_mcp -p test_cloud_auth.py`.
The lost-response regression goes through the MCP server, updater client, panel
router and SQLite worker with simulated CI evidence and installer outcomes.

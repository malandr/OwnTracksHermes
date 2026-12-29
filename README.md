# OwnTracks for Hermes Agent

Connects [OwnTracks](https://owntracks.org) to [Hermes Agent](https://github.com/NousResearch/hermes-agent)
(Nous Research), so Hermes can answer questions like:

- "Where am I right now?" / "Where is Anna?"
- "Where was I yesterday afternoon?" / "When did I get to the office today?"
- "How far is Anna from home?"
- "How many kilometres did I drive this week?"
- "Remind me to buy milk when I'm at Edeka." / "Tell me when Anna gets home."

The project has two parts:

1. **`owntracks-mcp`**: an MCP server (Python) that queries the REST API of the
   [OwnTracks Recorder](https://github.com/owntracks/recorder). It works with Hermes and
   with any other MCP client (Claude Desktop, Cursor, …).
2. **`skills/owntracks/SKILL.md`**: a Hermes skill that tells the agent when and how to use
   the tools (always state how old a position is, summarise stays, respect privacy).

Access to the Recorder is **read-only**; its delete endpoint (`/api/0/kill`) is
never called. The server writes its own reminder list, and — only if you
explicitly enable MQTT and allowlist a device — it can send that device an
OwnTracks `reportLocation` command to request a fresh fix (see
[Requesting a fresh location](#requesting-a-fresh-location-write)). That tool
is honestly marked as a write (`readOnlyHint: false`), never as a read.

```
OwnTracks app ──MQTT/HTTP──▶ OwnTracks Recorder ◀──HTTP── owntracks-mcp ◀──MCP (stdio)── Hermes Agent
```

## Tools

| Tool (in Hermes: `mcp_owntracks_…`) | Purpose |
|---|---|
| `get_last_location(user?, device?)` | Latest position: address, regions, age, **freshness** (`fresh` ≤300 s, `recent` ≤3600 s, `stale`, `unknown`), named-place status, accuracy, speed, battery, map link. No `user` → everyone (each person via their primary device, if configured). `user="me"` → default user. |
| `get_location_history(user, device?, start?, end?, max_points?, stay_min_minutes?)` | History for a time range: distance travelled, top speed, **stays** (where and how long) and a thinned-out route. |
| `get_distance(lat?, lon?, user?, device?, place?)` | Straight-line distance from the latest position to a point, a named place, or `OWNTRACKS_HOME` when no target is given. |
| `list_devices()` | All users and devices, with each person's primary device. |
| `list_places()` | Configured named places (`OWNTRACKS_PLACES_JSON`) with centre and radius. Locations report `inside` / `outside` / `uncertain` per place, honouring GPS accuracy. |
| `request_fresh_location(user?, device?, wait_seconds?)` | **Write.** Ask an allowlisted device for a fresh fix (MQTT `reportLocation`) and verify a qualifying new fix reaches the Recorder. See below. |
| `reverse_geocode(lat, lon)` | Address from the Recorder's geocache. |
| `owntracks_status()` | Connection check, active configuration (no secrets) and reminder checker health. |
| `create_location_reminder(text, place, trigger?, user?, …)` | "Remind me of X when I arrive at / leave Y". See [Location reminders](#location-reminders). |
| `list_location_reminders(include_inactive?)` | Show reminders. |
| `delete_location_reminder(reminder_id)` | Remove a reminder. |

Time arguments accept `now`, `today`, `yesterday`, relative values like `30m`, `6h`, `2d`,
`1w`, as well as `2026-09-27` or `2026-09-27T14:30` (local time zone).

## Requirements

- A running **OwnTracks Recorder** that the machine running Hermes can reach over HTTP
  (default port `8083`). If you don't have one yet,
  [owntracks/quicksetup](https://github.com/owntracks/quicksetup) is the quickest route,
  or `docker run -p 8083:8083 owntracks/recorder`.
- Python ≥ 3.10, ideally with [`uv`](https://docs.astral.sh/uv/).

## Installing in Hermes

### 1. Register the MCP server

Install the command once (recommended, and needed for location reminders):

```bash
uv tool install git+https://github.com/de-niji/OwnTracksHermes
# update later with: uv tool upgrade owntracks-mcp
```

Then in `~/.hermes/config.yaml` (full example: [`examples/hermes-config.yaml`](examples/hermes-config.yaml)):

```yaml
mcp_servers:
  owntracks:                 # keep this name, the skill expects mcp_owntracks_* tools
    command: owntracks-mcp   # or: uvx --from git+https://github.com/de-niji/OwnTracksHermes owntracks-mcp
    env:
      OWNTRACKS_URL: "http://localhost:8083"
      OWNTRACKS_TIMEZONE: "Europe/Berlin"
      OWNTRACKS_DEFAULT_USER: "alice"
      OWNTRACKS_DEFAULT_DEVICE: "phone"
      OWNTRACKS_HOME: "51.9607,7.6261"
    timeout: 60
```

If Hermes cannot find `owntracks-mcp` on its `PATH`, use the absolute path
(`which owntracks-mcp`, usually `~/.local/bin/owntracks-mcp`).

Put passwords in `~/.hermes/.env` and reference them in the config as `${OWNTRACKS_PASSWORD}`.

### 2. Install the skill

Either of these works:

```bash
# a) copy it
cp -r skills/owntracks ~/.hermes/skills/

# b) or load it straight from the cloned repo, in ~/.hermes/config.yaml:
# skills:
#   external_dirs:
#     - /home/<you>/OwnTracksHermes/skills
```

### 3. Test

```bash
hermes mcp test owntracks      # should report 11 tools
hermes chat
> Where am I right now?
```

## Location reminders

Ask Hermes things like:

- "Remind me to buy milk when I'm at the Edeka on Hammer Straße."
- "When I leave work, remind me to take the parcel."
- "Tell me every time Anna gets home."
- "Remind me to get cash when I'm at the station, but only today."

The place can be a **region from the OwnTracks app** (most reliable, since the phone reports
entering and leaving immediately), `home`, or any address, which Hermes turns into coordinates
first (default radius 150 m).

Reminders are delivered by a Hermes **no-agent cron job**. It runs a small check script every
minute. That costs no tokens and says nothing unless a reminder fires. Set it up once:

```bash
owntracks-mcp setup-reminders
# writes ~/.hermes/scripts/owntracks-reminders.sh and prints the cron command, e.g.:
hermes cron create "every 1m" --no-agent --script owntracks-reminders.sh \
  --deliver telegram --name owntracks-reminders
```

Replace `telegram` with where you want the reminder (`signal:+49…`, `discord:#channel`, …).
A reminder then arrives like:

```
📍 Buy milk
(You arrived at Edeka, 17:42)
```

Details:

- A reminder fires once unless it was created with `repeat`. `expires` ends it automatically.
- If you are already at the place when you create an "arrive" reminder, it waits for the
  next arrival.
- Delay = how often your phone reports (OwnTracks "significant changes" mode can be minutes)
  + up to one minute for the check. For places that matter, define a region in the app.
- If the Recorder is unreachable for 15 minutes, you get one warning, and another message
  when it is back.
- Reminders are stored in `~/.hermes/owntracks/reminders.json`. Because cron scripts don't
  see the MCP server's environment, the server also keeps its Recorder settings in
  `~/.hermes/owntracks/recorder.json` (file mode 0600) for the checker.
  Set `OWNTRACKS_DATA_DIR` to use a different folder.

## Requesting a fresh location (write)

`request_fresh_location` asks a phone for a new fix instead of waiting for its
next scheduled report. It is **off by default** and needs both switches:

```bash
OWNTRACKS_MQTT_ENABLED=true
OWNTRACKS_MQTT_HOST=mqtt.example.com
OWNTRACKS_MQTT_USERNAME=owntracks-cmd        # dedicated, least-privilege
OWNTRACKS_MQTT_PASSWORD=…                    # secret; never persisted for the checker
OWNTRACKS_REPORT_LOCATION_ALLOW=anna/iphone,nico/pixel   # empty = nobody
# Recorder identity -> exact MQTT identity (topics are case-sensitive; a
# device recorded as amalash/ipad-pro may subscribe as "amalash/iPad Pro"):
OWNTRACKS_MQTT_IDENTITY_MAP_JSON={"anna/iphone":"anna/iphone","nico/pixel":"nico/pixel"}
```

How a request behaves:

1. **Identity mapping + allowlist first.** The Recorder name is not
   necessarily the MQTT topic identity, so each commanded device needs an
   explicit `OWNTRACKS_MQTT_IDENTITY_MAP_JSON` entry; missing mapping →
   `identity_unmapped`, nothing published (guessing could command nobody
   while a broker PUBACK looks like success). The allowlist is then checked
   against the exact mapped MQTT identity, case-sensitively. Not allowlisted
   or MQTT disabled → nothing is published; the outcome says why.
2. **Already-fresh short-circuit.** If the latest fix is ≤300 s old
   (`freshness: "fresh"`), it is returned without commanding the device.
3. **Per-device lock + rate limit.** Concurrent requests for one device
   serialize; repeat requests are limited to one per
   `OWNTRACKS_REPORT_LOCATION_MIN_INTERVAL_S` (default 60 s).
4. **Publish.** `{"_type":"cmd","action":"reportLocation"}` to
   `owntracks/<user>/<device>/cmd`, QoS 1, **non-retained** (a retained
   command would re-fire on every reconnect). A QoS 1 PUBACK only proves the
   *broker* took the message — not that the phone received it.
5. **Verify in the Recorder.** The tool polls the Recorder and reports
   `verified: true` only for a valid fix strictly newer than the
   pre-request baseline, not implausibly future-dated, that carries the
   requested trigger (`t: "r"`, within a 300 s clock-skew window) or is
   timestamped at/after the request second (`post_request_fix_observed` — a
   scheduled fix in that second cannot be proven causal). A delayed older
   fix, even an old `t: "r"`, does not count. `publish_state` distinguishes
   `not_sent` / `unknown` (publish attempted, PUBACK lost — `request_sent:
   null`, never auto-retry) / `broker_acknowledged`; if the Recorder is
   unreachable after a PUBACK the outcome is `verification_unavailable`,
   preserving the send evidence. Each one-shot MQTT connection uses a unique
   client id (configured id as prefix) so concurrent requests cannot take
   over each other's session.
6. **Honest timeout.** If nothing qualifying arrives, the outcome is
   `timeout_unverified` with the last known fix. There is **no heartbeat**:
   silence does not prove the device is offline, asleep, or unreachable, and
   the tool never claims otherwise.

Freshness everywhere: `fresh` ≤300 s, `recent` ≤3600 s, `stale` after that,
`unknown` without a usable timestamp. A stale fix is where the device *was*,
not where it is.

## Configuration (environment variables)

| Variable | Required | Meaning |
|---|---|---|
| `OWNTRACKS_URL` | yes | Base URL of the Recorder, e.g. `http://localhost:8083` or `https://example.com/owntracks` (without `/api/0`) |
| `OWNTRACKS_USERNAME` / `OWNTRACKS_PASSWORD` | no | HTTP basic auth, if a reverse proxy (nginx, Caddy, Traefik) sits in front |
| `OWNTRACKS_VERIFY_SSL` | no | `true` (default), `false`, or the path to a CA bundle |
| `OWNTRACKS_TIMEZONE` | no | e.g. `Europe/Berlin`. Defaults to the system time zone |
| `OWNTRACKS_DEFAULT_USER` | no | Who "I" / `me` is |
| `OWNTRACKS_DEFAULT_DEVICE` | no | Default device of that user |
| `OWNTRACKS_HOME` | no | `lat,lon` of home, for "how far from home" |
| `OWNTRACKS_TIMEOUT` | no | HTTP timeout in seconds (default 15) |
| `OWNTRACKS_DATA_DIR` | no | Where reminders are stored (default `$HERMES_HOME/owntracks`, i.e. `~/.hermes/owntracks`) |
| `OWNTRACKS_PRIMARY_DEVICES_JSON` | no | Primary device per person, e.g. `{"anna":"iphone","nico":"pixel"}`. Person queries (last location, history, distance, reminders, fresh-location requests) use it when no device is named; "everyone" lists one entry per person. |
| `OWNTRACKS_PLACES_JSON` | no | Named places, e.g. `{"home":{"lat":51.96,"lon":7.62,"radius_m":150},"school":{"lat":51.95,"lon":7.60}}` (`radius_m` defaults to 150). Locations report `inside`/`outside`/`uncertain` per place — uncertain when the GPS accuracy circle straddles the boundary. Also usable as reminder places and `get_distance(place=…)`. |
| `OWNTRACKS_REPORT_LOCATION_ALLOW` | no | Exact MQTT identities that may be sent `reportLocation`: comma-separated `user/device` or `user/*`, case-sensitive. **Empty/unset = nobody.** There is no "everyone" form. |
| `OWNTRACKS_MQTT_IDENTITY_MAP_JSON` | for `request_fresh_location` | Recorder identity → exact MQTT identity, e.g. `{"amalash/ipad-pro":"amalash/iPad Pro"}`. No mapping = fail closed, nothing published. |
| `OWNTRACKS_MQTT_ENABLED` | no | `true` enables publishing `reportLocation`. Default `false`. |
| `OWNTRACKS_MQTT_HOST` / `OWNTRACKS_MQTT_PORT` | if MQTT enabled | Broker address (port default 1883). |
| `OWNTRACKS_MQTT_USERNAME` / `OWNTRACKS_MQTT_PASSWORD` | no | Broker credentials. Use a dedicated least-privilege user that may only publish to `owntracks/+/+/cmd` if your broker supports ACLs. The password is never persisted to the reminder checker's `recorder.json`. |
| `OWNTRACKS_MQTT_TLS` | no | `true` for TLS to the broker (default `false`). |
| `OWNTRACKS_MQTT_TOPIC_PREFIX` | no | Command topic prefix (default `owntracks` → `owntracks/<user>/<device>/cmd`). |
| `OWNTRACKS_MQTT_CLIENT_ID` | no | MQTT client id prefix (default `owntracks-mcp`); a unique suffix is added per one-shot connection, so broker ACLs should key on username/prefix, not an exact client id. |
| `OWNTRACKS_REPORT_LOCATION_TIMEOUT_S` | no | Default wait for a verifying fix (default 30). |
| `OWNTRACKS_REPORT_LOCATION_POLL_INTERVAL_S` | no | Recorder polling interval while waiting (default 2). |
| `OWNTRACKS_REPORT_LOCATION_MIN_INTERVAL_S` | no | Per-device rate limit between requests (default 60). |

Addresses only appear if the Recorder does reverse geocoding (`OTR_GEOKEY`).
Named places like "Home" or "Work" come from the **regions** (waypoints) set up in the OwnTracks app.

## Security

The OwnTracks Recorder has **no authentication of its own**. Anyone who can reach its API can
read, and even delete, all data. So:

- Keep the Recorder reachable only locally or over a VPN, or put a reverse proxy with basic
  auth in front of it (and use `OWNTRACKS_USERNAME` / `OWNTRACKS_PASSWORD`).
- Towards the Recorder this MCP server is read-only and never calls the delete endpoint.
  Its read tools are marked `readOnlyHint`. The reminder tools write the local reminder
  file, and `request_fresh_location` is a genuine write/command tool
  (`readOnlyHint: false`, open-world): gateways and clients should gate it separately
  from the reads, and the server additionally requires the device to be allowlisted
  with MQTT explicitly enabled.
- The MQTT password (and all MQTT/report-location settings) are excluded from the
  settings persisted to `recorder.json` for the reminder checker, which never
  publishes commands.
- Location data is very personal. The skill instructs Hermes to share it only with the
  person asking.

## Running as an HTTP server (optional)

If Hermes runs on a different machine than the Recorder:

```bash
owntracks-mcp --transport streamable-http --host 0.0.0.0 --port 8765
```

```yaml
mcp_servers:
  owntracks:
    url: "http://recorder-host:8765/mcp"
```

Don't expose this port to the internet unprotected.

## Development

```bash
uv venv && uv pip install -e ".[dev]"
.venv/bin/pytest
```

The tests run against a simulated Recorder (`tests/fake_recorder.py`). One of them launches the
real server over stdio, the way Hermes does. Tested with MCP Python SDK 1.x and 2.x.

## License

MIT

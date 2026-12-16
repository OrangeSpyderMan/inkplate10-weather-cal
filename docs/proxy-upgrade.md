# Upgrading to a WeatherProxy-only calendar

The calendar now requires WeatherProxy. Install the matching proxy first.
The calendar cannot fetch weather directly if the proxy is unavailable.
Existing display URLs, image profiles and the calendar MQTT snapshot topics
are retained. Firmware does not need an upgrade.

## Choose a path

| Current setup | Recommended action |
| --- | --- |
| New calendar on systemd, Docker or Podman | Run `./bin/install_server` and choose standalone. The installer provisions a private proxy. |
| New calendar using an existing proxy | Choose shared. Supply the URL as seen from the calendar, the location ID and a calendar token. |
| Calendar already using a local native proxy | Choose update, then both. The menu appears only for a running local proxy. |
| Calendar using a separately managed proxy | Upgrade that proxy first, then update the calendar. The calendar installer leaves remote services alone. |
| Existing OpenWeatherMap v3/v4 or AccuWeather calendar | Run update with the installer for the current deployment and confirm migration. |
| Existing Proxmox or custom OCI calendar | Use the [two-stage component migration](weather-proxy.md#migrating-an-existing-calendar) on the persistent configuration before replacing the calendar image. The Proxmox creation helpers remain fresh-install tools. |

## Before an upgrade

1. Keep the previous application release or image digest, service definitions,
   configuration, environment and a consistent backup of persistent data.
   Protect these backups like credentials. Use the same Compose project and
   volume names on upgrade.
2. Run from a trusted checkout outside the service-owned installation. For
   Compose, install Python 3, PyYAML, requests and system timezone data on
   the installer host. Native setup installs its Debian/Ubuntu prerequisites,
   including `acl`. The native proxy data filesystem must support POSIX ACLs.
   Use environment placeholders for credentials in the Compose YAML.
3. For an existing direct provider, have the location ID, coordinates and
   IANA time zone ready. Check that the local port 8090 is available. If an
   independently managed proxy already owns that port, use the two-stage
   migration instead of provisioning another one.
4. For Netatmo, identify the authorized user and station. A former
   first-station default requires an explicit device ID. Disable any extra
   scheduled producers. Only one process may rotate the account token.
   Compose migration copies the latest token from the stopped producer at
   `/srv/inkplate/server/data/netatmo-token.json`. Use the component installer
   with `--token-file` for a custom volume or token path.

For example, preview and then run a native upgrade with the same choices.

```sh
./bin/install_server --mode systemd --dry-run
./bin/install_server --mode systemd
```

Use `--mode docker` or `--mode podman` for Compose. Dry runs preview the plan.
Actual forecast coverage, token ownership and network readiness are checked
during installation. A direct-provider conversion requires starting the
proxy even if the calendar restart is deferred.

For unattended migration, supply an owner-only JSON file with `--answers FILE
--non-interactive`. Replace these example coordinates and identifiers.
Add `netatmo_user_id` and `netatmo_device_id` where applicable.

```json
{
  "existing_action": "update",
  "migrate_direct": true,
  "weather_proxy_location": "landry",
  "latitude": 45.57,
  "longitude": 6.74,
  "timezone": "Europe/Paris",
  "start_now": true
}
```

For an already proxied native installation, unattended updates operate on
the calendar alone unless `update_components` is explicitly set to `both`
or `weather-proxy`. Detection requires a configured loopback address, matching
running native units and a healthy endpoint. The installer never selects a
stopped or unrelated proxy for this update.

## What changes during migration

The installer reads the existing settings, stops the old producer, reads the
latest token and prepares a private migration plan. It retains the output
profiles, units, forecast preferences and calendar MQTT topics. The old web
process can continue serving its previous files while the proxy starts.
Use update for the conversion. Reconfigure display preferences separately
after verifying the new installation.

The proxy first verifies a usable forecast and fresh measurements from each
selected module. The installer checks the calendar's own credentials and slot
selection before it replaces the calendar YAML. An upstream outage can
therefore delay initial migration. Once migrated, an unavailable forecast
can still produce a calendar with fresh station measurements.

| Resource | Native systemd | Managed Compose |
| --- | --- | --- |
| Calendar configuration | `/srv/inkplate/server/config/config.yaml` | `server/config/config.yaml` |
| Calendar environment | `/etc/inkplate/weather.env` | `.env` |
| Migration plan | `/etc/inkplate/migration/plan` | `.weathercal-migration/plan` |
| Proxy configuration and secrets | `/srv/weatherproxy` | `.weathercal-migration/proxy` |
| Proxy data | `/srv/weatherproxy/data` | `.weathercal-migration/data` |
| Rotating tokens | `/srv/weatherproxy/private/tokens.sqlite3` | `.weathercal-migration/data/weather-proxy.tokens.sqlite3` |

The standalone Compose override is `.weathercal-migration/compose.json`.
Keep the entire private directory, including data, across builds. The proxy
is reachable from the host at `127.0.0.1:8090` and from the calendar at
`http://weather-proxy:8090`. Native installs connect over loopback. For an
IPv6-only shared service use an explicit address such as `http://[::1]:8090`
for same-host traffic. Use authenticated HTTPS over a network.

The native installer grants the worker read access to administrator-owned
provider settings through the dedicated `weatherproxy-config` group. Keep
that group exclusive to the worker.

Native calendar releases and virtual environments live below
`/opt/inkplate/releases`. The administrator switches `/opt/inkplate/current`.
The producer, web server and diagnostics listener use separate identities and
environment files generated from the calendar environment. Update that source
and rerun the installer when changing credentials. The renderer writes maps
and outputs under the data directory. Only the producer needs Google credentials.
Retain older release trees until validation and rollback checks are complete.

## Access and behaviour changes

- Managed proxies use different admin and calendar tokens. On a shared
  proxy, configure `api_token` and `calendar_access` as shown in the
  [example](../weather-proxy.example.yaml). Give the calendar only the
  restricted credential. The broker and webhooks have separate authentication.
- The PWA shows the configured location and coordinates. Add approved IDs
  to `weather.shared_locations` on the calendar and `calendar_access.locations`
  on the proxy. The selector changes the live panel. The PNG still follows
  `weather.location`. Full station observations and module IDs stay off the
  PWA API.
- Set `INKPLATE_STATUS_PASSWORD` in the calendar environment to enable
  `/status` and `/api/v1/status`. Use HTTP Basic with username `operator`
  over HTTPS. Both routes default to 404. Keep monitoring on `/api/v1/health`
  and `/api/v1/ready`.
- The optional [authenticated MQTT overlay](mqtt.md#authenticated-mqtt) supports
  TLS and separate service identities. The development broker publishes on
  loopback only. Keep legacy diagnostics on an isolated network.
- A zero forecast count hides the panel. A missing map renders a placeholder.
  When the proxy cannot be reached, the last completed calendar remains
  available and an always-on producer retries.

## Verify and recover

Check `/api/v1/ready` on each service. Proxy readiness requires a recent
worker cycle on this release. A healthy worker can report an upstream failure.
Inspect the authenticated proxy status, the timestamp of the last successful
forecast, the image, the configured location and any MQTT clients.
Review `journalctl -u weather-proxy-worker -u inkplate-producer` on systemd
or the Compose logs. Do not copy tokens or full diagnostic payloads into
tickets.

**If initial verification fails**, keep the old producer stopped. Correct the
connectivity or upstream problem and rerun update with the original location ID.
The installer resumes the existing plan. If the YAML was switched just before
an interruption, rerunning update completes the environment switch after
checking the original backup and the recorded file hashes. It refuses to
overwrite intervening edits. Changes to the old configuration or
credentials invalidate its fingerprints. Preserve the plan and resolve the
difference before regenerating it. A completed proxy update can remain active
after a subsequent calendar failure. Check both versions before retrying.

**For rollback**, stop the new producer and proxy worker. Preserve their current
state and restore the old release or image, service definitions and the
`.direct-provider.bak` copies beside the calendar YAML and environment file.
If the proxy has rotated a Netatmo token, transfer the latest credential from
the private token database to the previous token store before starting the old
producer. An old environment backup alone may no longer work. Never start both
token owners. For a proxy-only rollback, older versions that used the shared
cache for OAuth credentials also need the newest token transferred back.

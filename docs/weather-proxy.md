# Running WeatherProxy

WeatherProxy owns upstream weather acquisition for all calendars. Use
[the upgrade guide](proxy-upgrade.md) for an existing calendar. New standalone
installs deploy a local proxy. One shared proxy can also serve many calendars.

## Configuration

Start with [weather-proxy.example.yaml](../weather-proxy.example.yaml). Configure
coordinates, IANA timezone, and stable ID for each location. Account IDs refer
to credentials and a shared request budget; location IDs identify public feeds.
Supported upstream providers are `openweathermapv3`, `openweathermapv4`,
`accuweather`, and `netatmo`.

Keep secrets in environment variables or a mode-0600 `weather.env` alongside the
installed config. The environment file supports literal `KEY=value`, JSON double
quoted values, and single quoted values; it is never executed as shell code.
The runtime reads `/config/weather.env` by default. Set `WEATHER_PROXY_ENV_FILE`
for a different path. Existing environment variables take precedence.

Each forecast has its own `refresh_minutes`, `stale_minutes`, and `num_hours`.
OWM defaults to 24 hourly slots, AccuWeather to its 12-hour horizon. Each Netatmo
account has a `reconcile_minutes` interval (default 30 minutes). Events can prompt
an earlier fetch, at most once per `event_min_seconds` (default 60 seconds).
Per-account hourly and ten-second request budgets cover every actual HTTP call,
including authentication and location lookup. These are operator-selected
budgets, not assertions about the provider's allowance; tune them for your plan
and number of locations. Provider 429 responses trigger account-wide cooldown
and respect `Retry-After`. Forecast timeouts, connection failures and HTTP 5xx
errors retry after 30 seconds, then double up to ten minutes, with up to five
seconds of jitter. Other failures retain the one-hour backoff ceiling. A
successful fetch restores the configured refresh interval. Retries consume the
same request budgets as scheduled fetches.

## Storage

SQLite is the default and currently the only backend:

```yaml
storage:
  backend: sqlite
  path: /data/weather-proxy.sqlite3
```

Use a persistent **local** filesystem, not NFS, for the database and its WAL.
The native installer sets `WEATHER_PROXY_STORAGE_PATH` to its persistent
`data/weather-proxy.sqlite3`, overriding the YAML path. For manual native runs,
relative storage paths resolve against the configuration directory.
The worker migrates rotating OAuth credentials to a separate private SQLite
file at startup. Native installs use `private/tokens.sqlite3` and a group-readable
cache under `data`. Containers use `weather-proxy.tokens.sqlite3` beside the cache.
Keep both stores private. Use SQLite backup tooling or stop both services before
copying the databases and WALs. See [the upgrade guide](proxy-upgrade.md).

The storage protocol in `server/weather_proxy/storage.py` separates documents,
atomic revisions, durable event deduplication, worker leases, and quota
reservations from SQL. A future cloud implementation must preserve those
semantics using transactions or conditional writes. It does not need shared
filesystem access. Only the worker writes weather state; web processes write the
inbox. A renewable lease prevents concurrent workers from refreshing the same
deployment. Use a separate store and MQTT client ID for independent deployments.

## Installers

For a running native proxy on the same host as the calendar, the
[calendar installer](../server/README.md#updating-a-local-weatherproxy)
can update both services together or either component individually.
Select `update` in `./bin/install_server --mode systemd` to see the choices
when the calendar connects over loopback.

The component installer accepts a complete multi-location config and optional
environment file. It preserves existing config, secrets, and data during updates;
`--replace-config` explicitly replaces config/secrets and keeps private `.bak`
copies. It does not log secret values. Preview with `--dry-run`.

```sh
python3 bin/install_server.py --component weather-proxy --mode docker \
  --config weather-proxy.yaml --env-file weather.env --build --start

python3 bin/install_weather_proxy.py --mode podman \
  --config weather-proxy.yaml --env-file weather.env --build --start

sudo python3 bin/install_weather_proxy.py --mode systemd \
  --config weather-proxy-native.yaml --env-file weather.env --start

# Proxmox VE 9 native OCI/LXC deployment (experimental, fresh CT only):
python3 bin/install_weather_proxy.py --mode proxmox --config weather-proxy.yaml \
  --env-file weather.env --ctid 123 --storage local-lvm --tag v4.2.0
```

Docker and Podman installs generate a Compose file with a read-only config mount
and persistent host data directory. They use a matching unprivileged runtime UID;
rootless Podman uses `keep-id`. Podman mounts include SELinux relabeling. Omit
`--build` to pull `ghcr.io/orangespyderman/weatherproxy:next`, or select a released
tag/digest with `--image`. These images will become available after the branch is
merged and publication runs. `--port` controls the host mapping; container configs
should bind to port 8090 on `0.0.0.0`. Host publication defaults to
`127.0.0.1`. Use `--bind` with an explicit address for a network deployment.
Restrict access and provide TLS before sending credentials across a network.

Native installs require Python 3.11+, venv support, systemd, root, and network
access for dependencies. The data filesystem must support POSIX access control
lists. The installer uses the distribution `acl` package for `setfacl` and
installs it automatically on Debian and Ubuntu if missing. On other systems
install it before upgrading.

The worker makes the cache directory private during startup. After migrating
legacy tokens and truncating the SQLite journal, it grants the web account
access to the sanitized configuration and cache. Webhook ingestion needs
write access to SQLite and its journal files. The rotating token database stays
in the worker's private directory. If migration or ACL setup fails, correct
the underlying error and restart the worker before starting the web service.

The installer sets up the standalone Python package, creates the
`weatherproxy` and `weatherproxy-web` users, and installs separate `weather-proxy-web` and
`weather-proxy-worker` units. Inspect them with `journalctl -u weather-proxy-web
-u weather-proxy-worker`. Config must bind to an unprivileged port.

The image is also an OCI application with `weather-proxy serve` as its default
process, supervising web and worker children and handling shutdown signals.
Prepare a portable OCI archive with:

```sh
python3 bin/install_weather_proxy.py --mode oci --config weather-proxy.yaml \
  --env-file weather.env --image ghcr.io/orangespyderman/weatherproxy:v4.2.0
```

This mode uses Podman to export an OCI archive and writes mount metadata; it
does not provision a host. An OCI host must provide `/config/weather-proxy.yaml`,
optional `/config/weather.env`, persistent writable `/data`, and suitable
ownership for image UID/GID 10001. The archive includes the application runtime.
Keep config and data mounts separate when updating the image. Never run multiple
writer deployments against an NFS-mounted SQLite file.

The Proxmox mode reuses the existing Python OCI/LXC installer with the proxy
image, entry point, user, config/data mounts, and health probe. It accepts the
complete config instead of asking for calendar/Google credentials. The existing
shell `bin/deploy_proxmox_oci` remains a calendar deployment tool; use the component
installer above for a standalone proxy.

For a manual Compose deployment:

```sh
docker compose -f docker-compose.weatherproxy.yml up -d --build
```

Or install a wheel and use the separate entry points:

```sh
pip install inkplate_weather_proxy-4.2.0-py3-none-any.whl
weather-proxy check --config weather-proxy.yaml
weather-proxy serve --config weather-proxy.yaml
# Separate processes, useful for systemd and independently managed containers:
weather-proxy web --config weather-proxy.yaml
weather-proxy worker --config weather-proxy.yaml
```

## Migrating an existing calendar

The component installer can convert an existing direct OWM 3, OWM 4, or
AccuWeather configuration into a proxy deployment. Preparation preserves calendar
outputs, Google/map configuration, units, forecast selection, and diagnostic MQTT
settings. Forecast credentials move into the proxy's private environment file;
Netatmo module selections and the latest persisted refresh token are carried
over. Legacy `current_temperature` configuration is supported.

Run migration using a trusted Python installation with PyYAML and requests.
Never run a service-owned virtual environment as root. You can also use the installed
`weather-proxy migrate-calendar` command. Ordinary installation from an already
prepared proxy YAML still needs only the standard library to bootstrap.

First preview the conversion. Supply actual coordinates, an IANA timezone, and
a proxy URL reachable **from the calendar runtime**; these cannot be safely
inferred from a geocoding place name or from the installer's network namespace.

```sh
python3 bin/install_weather_proxy.py \
  --mode docker --migrate-calendar /srv/inkplate/server/config/config.yaml \
  --env-file /etc/inkplate/weather.env --latitude 45.57 --longitude 6.74 \
  --timezone Europe/Paris --location-id landry \
  --proxy-url http://127.0.0.1:8090 --build --dry-run
```

For Netatmo, also supply `--netatmo-user-id` unless the existing configuration or
environment already provides it. Supply `--netatmo-device-id` when the old
configuration relied on selecting the first station. `--token-file` overrides
the normal server-relative token path, useful when exporting container data.
Use `--mqtt-broker` if the old broker hostname was internal to a Compose network
that the new proxy will not join.

After preview, stop the old calendar producer before generating the real plan
and starting the proxy, so only one process owns Netatmo token rotation. Rerun
without `--dry-run`, adding `--start` to deploy/start the proxy. The generated
`INSTALL_DIR/migration` directory contains private proxy config/secrets, a
candidate calendar config, and source fingerprints. **The calendar is still
unchanged.** Existing proxy configuration is not silently replaced.
Use `--migration-dir` for a fresh plan when regenerating one; previously generated
plans are not overwritten. Replacing an existing proxy config also requires
`--replace-config` explicitly.

Once the proxy has acquired weather, activate the candidate:

```sh
weather-proxy migrate-calendar --output-dir weather-proxy-install/migration \
  --activate --verify-url http://127.0.0.1:8090 --wait-seconds 180
```

Alternatively, add `--start --activate-calendar --verify-url URL` to the
installer command to perform the verified cutover after deployment.
The installer waits up to `--migration-timeout` seconds (default 180) for data.
`--verify-url` is the URL reachable from the installer host; it can differ from
the URL embedded in the calendar config. Cutover checks the actual calendar
forecast selection and fresh configured Netatmo modules, creates a private
`config.yaml.direct-provider.bak`, and atomically replaces the calendar config.
It refuses to overwrite a changed source config/environment or a rotated source
token file. The original environment file is preserved. If proxy API auth is
used, put `WEATHER_PROXY_TOKEN` into that calendar environment file beforehand;
the generated calendar YAML references it rather than embedding the secret.

Restart the calendar web and producer services after activation. For a native
calendar these are `inkplate` and `inkplate-producer`; for Compose, recreate the
`inkplate` and `producer` services in the calendar deployment. This reloads the
new provider and enables browser forwarding. The installer does not stop or
restart an existing calendar automatically. OCI archive export prepares files
only; deploy that archive before separately activating the plan.

The preparation command is also available independently:

```sh
weather-proxy migrate-calendar --calendar-config server/config/config.yaml \
  --env-file .env --latitude 45.57 --longitude 6.74 --timezone Europe/Paris \
  --location-id landry --proxy-url http://weather-proxy:8090 \
  --output-dir migration-plan --dry-run
```

The backup preserves the direct-provider configuration. Netatmo rollback also
requires stopping the proxy worker and transferring its **latest** refresh token
back to the calendar; the old token backup may have been rotated since cutover.

## Netatmo setup

Configure the account's `user_id` and the station/module IDs on each location.
Authorize the Netatmo application with `read_station`. Expose only
`POST /api/v1/integrations/netatmo/webhook` through your public HTTPS reverse
proxy. Do not put an interactive login in front of that route; it authenticates
the raw body using Netatmo's HMAC signature. Other API routes can require the
configured `api_token` as a Bearer token.

Stop the worker before inspecting/changing registrations, since registration
may refresh its OAuth tokens. Inspect first, then append the desired URL:

```sh
weather-proxy webhooks --account netatmo --config weather-proxy.yaml
weather-proxy register-webhook --account netatmo --config weather-proxy.yaml \
  --url https://weather.example.net/api/v1/integrations/netatmo/webhook
```

For a native installation, run these operations as the worker user from
the installation directory. Use the same environment as the worker so the
registration command reads and updates its rotating token.

```sh
cd /srv/weatherproxy
export WEATHER_PROXY_ENV_FILE="$PWD/weather.env"
export WEATHER_PROXY_STORAGE_PATH="$PWD/data/weather-proxy.sqlite3"
export WEATHER_PROXY_SHARED_CACHE="$WEATHER_PROXY_STORAGE_PATH"
export WEATHER_PROXY_TOKEN_PATH="$PWD/private/tokens.sqlite3"
./venv/bin/weather-proxy webhooks --account netatmo --config weather-proxy.yaml
```

Restart the worker afterward. Registration uses `/webhooks/v1/` and does not
replace or delete other integrations' registrations. Automatic developer-portal
registration is an alternative, with Netatmo's reauthorization requirements.

The initial implementation treats signed device/topology events as durable
cache invalidations, coalescing a station-data fetch. It **does not guess a
weather measurement payload from the control-device examples** in the upstream
guide. Polling distributes one account response across all configured stations
and preserves original per-module measurement timestamps. A live station capture
is still needed before adding direct weather delta ingestion. No live station
credentials or callback registration are required for automated tests.

## API and MQTT

```text
GET /api/v1/locations
GET /api/v1/locations/landry/weather?units=metric
GET /api/v1/locations/landry/observations?units=imperial
GET /api/v1/health
GET /api/v1/status
```

Locations returns `{ "locations": [...] }` with ID, name, coordinates, timezone.
An empty configuration returns an empty list. Weather and observations return
404 for unknown locations and 503 while a configured location awaits data.
All reads use cached state, support conditional ETags, and make no upstream calls.
`units` accepts `metric` or `imperial`; MQTT currently publishes metric state.

Weather schema **2.1** retains the calendar's `current` and `hourly` shapes and
adds `location`, `revision`, `forecast`, `measurement_metadata`, and
`observations`. `generated_at` is assembly time. Forecast freshness is based on
`forecast.fetched_at`; module measurements carry separate `observed_at`,
`received_at`, and `stale`. Measurement metadata identifies forecast fallback
versus an observation. A stopped worker cannot make old HTTP readings look live.
Revisions advance on state changes, including freshness transitions, rather than
on each client read. A forecast outage does not block observation publication.

For failed jobs, inspect `/api/v1/status` and the worker log. Each failure logs
the job, provider, exception category, consecutive count, retry delay and
HTTP requests. The job retains `last_failure_at` until success. Its `requests`
list describes the latest attempt, including successful calls before a failure.
Each entry shows a fixed endpoint label, duration in milliseconds and HTTP
status or transport error category. An empty list means no request was sent.
A successful response may still be followed by a validation error.
OpenWeather v4 can complete without daily temperature extremes if the daily
timeline times out. In this case the job succeeds and its `requests` list
still shows the timeout alongside the current and hourly responses.
URLs, dynamic identifiers, response bodies and exception messages are omitted.

With MQTT enabled, the configurable root defaults to `weatherproxy`:

```text
weatherproxy/availability
weatherproxy/locations/landry/weather
weatherproxy/locations/landry/current
weatherproxy/locations/landry/observations
weatherproxy/locations/landry/status
```

Location topics contain complete retained JSON state, with QoS 1 by default.
The current topic wraps `current` with revision, location, units and freshness.
Use the full weather topic for existing snapshot consumers. Reconnect republishes
state without changing measurement times. Topic deliveries are not atomic as a
group; use a single complete message or correlate revisions. Removed locations
have retained messages cleared once the broker is reachable. Availability reports
proxy broker connectivity; it does not promise fresh upstream data.

## Calendar and display integration

Select WeatherProxy in the existing calendar installer, or configure:

```yaml
weather:
  service: weatherproxy
  url: http://weather-proxy:8090
  location: landry
  token: ${WEATHER_PROXY_TOKEN:-}
  metric: true
  num_hourly_forecasts: 6
  forecastslicehours: 3
  forecastleadminutes: 15
current_conditions:
  source: weather
location: Landry, FR
```

Use `weather.shared_locations` to allow additional PWA locations. The top-level calendar location remains accepted for compatibility; map
coordinates come from proxy location metadata. Supply enough OWM hours for the
calendar's desired horizon. AccuWeather retains its evenly sampled 12-hour
behavior. Migration still requires a complete, fresh forecast.

When a valid proxy response has a stale or unavailable forecast, or too few
future slots, the calendar continues rendering at the configured interval.
It displays the date, fresh station readings and “Forecast unavailable”.
The producer stays degraded until a complete forecast returns. The calendar
never contacts the upstream provider directly. If the proxy itself cannot be
reached or returns an incompatible response, the producer keeps the previous
files and retries after two minutes.

The calendar web service filters discovery and weather reads to permitted locations and display fields. The web app displays a server-rendered calendar PNG and a live
conditions panel. The PNG's map, current readings, and forecast all use the
calendar server's `weather.location` setting.

The live panel shows its location name, forecast coordinates, and available
readings. It polls every 30 seconds while visible. The location chooser appears
only when WeatherProxy has multiple locations. For example, if `weather.location`
is `landry`, choosing another location updates the live panel while the calendar
PNG continues to show Landry. Browser background push and SSE are not implemented.

Point the Pico example's `MQTT_BASE_TOPIC` at
`weatherproxy/locations/landry/weather`. It retains the existing calendar-topic
option, adds keepalive/reconnect, and avoids identical redraws. Source observation
times and stale flags are displayed; a local timeout also detects a feed that
stops changing. Retained data can already be old at boot, so clients needing
precise age while the proxy is offline should synchronize their own clock and
compare measurement timestamps. Sleeping Inkplates keep their current lifecycle.

## Build and release assets

`WeatherProxy CI` builds and smoke-tests the isolated image and runs proxy tests
without calendar rendering dependencies. It builds wheel/sdist artifacts and
checks installed provider imports and packaged icon maps outside the checkout.
Calendar CI checks the provider-free runtime manifest, migration and installers.

`Publish Container Image` publishes both calendar and WeatherProxy images for
`linux/amd64` and `linux/arm64`, plus Python wheel/source artifacts. Release runs
attach the Python assets and a deployment bundle (installers, source, config
examples, and documentation) to the existing GitHub Release. `Publish Release`
continues explicitly dispatching the firmware and container workflows; creating
a release with `GITHUB_TOKEN` alone is not relied on to trigger these builds.

For a local distribution build:

```sh
python3 -m pip install build packaging
python3 bin/build_weather_proxy.py --version 4.2.0
```

Build staging happens in a temporary directory, leaving the checkout version
unchanged. See [the design](weather-proxy-design.md) for the architecture and
remaining validation against a real Netatmo station.

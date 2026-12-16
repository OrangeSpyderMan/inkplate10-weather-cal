#!/usr/bin/env python3
"""Install WeatherProxy without requiring calendar or Python dependencies first."""

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import sqlite3
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]


def write_file(path, content, dry_run, mode=0o600):
    if dry_run:
        print(f"Would write {path} (mode {mode:04o})")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def stage_proxy(destination):
    """Build from a clean source tree even on upgrades with old build products."""
    for name in ("pyproject.toml", "LICENSE", "proxy-constraints.txt"):
        shutil.copyfile(ROOT / name, destination / name)
    for name in ("weather", "weather_proxy"):
        package = ROOT / "server" / name
        for path in package.rglob("*"):
            if path.suffix != ".py" and path.name != "icon-map.json":
                continue
            if path.resolve() != path or not path.is_file():
                raise SystemExit(f"Unexpected proxy source file {path}")
            target = destination / path.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)


def verify_worker(directory, release, timeout=360):
    """Match progress to this deployment and the actual systemd main process."""
    deadline = time.monotonic() + timeout
    path = directory / "data/weather-proxy.sqlite3"
    while time.monotonic() < deadline:
        pid = subprocess.check_output(["systemctl", "show", "weather-proxy-worker",
                                       "--property=MainPID", "--value"], text=True).strip()
        if path.is_file() and pid and pid != "0":
            from contextlib import closing
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT value FROM documents WHERE key='worker/status'").fetchone()
            status = json.loads(row[0]) if row else {}
            if status.get("release") == release and str(status.get("pid")) == pid:
                print(f"Worker completed a cycle on release {release}")
                return
        time.sleep(2)
    raise SystemExit("WeatherProxy worker did not complete a cycle on the new release. Check its lease and journal.")


def systemd_unit(directory, command, release="development"):
    web = command == "web"
    settings = ([("WEATHER_PROXY_WEB_ONLY", "1")] if web else [
        ("WEATHER_PROXY_ENV_FILE", directory / "weather.env"),
        ("WEATHER_PROXY_TOKEN_PATH", directory / "private/tokens.sqlite3")])
    environment = "\n".join("Environment=" + json.dumps(f"{k}={v}") for k, v in settings)

    # systemd command parsing supports double quoted arguments, not shell quoting.
    executable = json.dumps(str(directory / "venv/bin/python3"))
    config = json.dumps(str(directory / ("data/weather-web.json" if web else "weather-proxy.yaml")))
    return f"""[Unit]
Description=WeatherProxy {command}
After=network-online.target{" weather-proxy-worker.service" if web else ""}
Wants=network-online.target

[Service]
User={"weatherproxy-web" if web else "weatherproxy"}
Group=weatherproxy
WorkingDirectory={directory}
{environment}
Environment=WEATHER_PROXY_RELEASE={release}
Environment={json.dumps(f"WEATHER_PROXY_SHARED_CACHE={directory}/data/weather-proxy.sqlite3")}
Environment={json.dumps(f"WEATHER_PROXY_STORAGE_PATH={directory}/data/weather-proxy.sqlite3")}
{"" if web else f'ExecStartPre={executable} -I -m weather_proxy prepare-web --config {config}'}
ExecStart={executable} -I -m weather_proxy {command} --config {config}
Restart=on-failure
RestartSec=5
TimeoutStopSec=40
UMask=0007
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths={json.dumps(str(directory / "data"))}
{"" if web else "ReadWritePaths=" + json.dumps(str(directory / "private"))}

[Install]
WantedBy=multi-user.target
"""


def compose_config(directory, image, port, build=False, mode="docker", bind="127.0.0.1"):
    # JSON is a YAML subset, and avoids introducing a bootstrap PyYAML dependency.
    service = {
        "image": image, "init": True, "restart": "unless-stopped",
        "ports": [f"{bind}:{port}:8090"],
        "user": f"{os.getuid() or 10001}:{os.getgid() or 10001}",
        "volumes": [f"{directory}:/config:ro", f"{directory / 'data'}:/data:rw"],
        "healthcheck": {"test": ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/api/v1/health', timeout=5)"],
                        "interval": "30s", "timeout": "10s", "retries": 3},
    }
    if build:
        service["build"] = {"context": str(ROOT), "dockerfile": "Dockerfile.weatherproxy"}
    if mode == "podman":
        if os.getuid():
            service["userns_mode"] = "keep-id"
        service["volumes"] = [value + ",Z" for value in service["volumes"]]
    return {"services": {"weather-proxy": service}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("docker", "podman", "systemd", "oci", "proxmox"), default="docker")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", type=Path, help="Complete multi-location proxy YAML; preserves all configured accounts")
    source.add_argument("--migrate-calendar", type=Path, help="Convert an existing direct-provider calendar configuration")
    parser.add_argument("--env-file", type=Path, help="Literal KEY=value secrets file")
    parser.add_argument("--install-dir", type=Path)
    parser.add_argument("--image", default="ghcr.io/orangespyderman/weatherproxy:next")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--bind", default="127.0.0.1", help="Published Compose host address")
    parser.add_argument("--build", action="store_true", help="Build the checkout instead of pulling a published image")
    parser.add_argument("--replace-config", action="store_true", help="Explicitly replace existing config/secrets (backups retained)")
    parser.add_argument("--start", action="store_true", help="Start or restart after configuration")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ctid", type=int)
    parser.add_argument("--storage")
    parser.add_argument("--tag")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--latitude", type=float)
    parser.add_argument("--longitude", type=float)
    parser.add_argument("--timezone")
    parser.add_argument("--location-id", default="calendar")
    parser.add_argument("--proxy-url", help="Proxy URL as reachable from the calendar runtime")
    parser.add_argument("--netatmo-user-id")
    parser.add_argument("--netatmo-device-id")
    parser.add_argument("--token-file", type=Path, help="Latest calendar Netatmo token file when outside the normal server data directory")
    parser.add_argument("--mqtt-broker", help="Override migrated broker address for the new deployment network")
    parser.add_argument("--activate-calendar", action="store_true", help="Verify proxy weather, back up, and switch the calendar config after deployment")
    parser.add_argument("--verify-url", help="Proxy URL reachable from this installer host, if different from --proxy-url")
    parser.add_argument("--migration-timeout", type=float, default=180, help="Seconds to wait for proxy weather before automatic calendar activation")
    parser.add_argument("--migration-dir", type=Path, help="Private output directory for a new migration plan")
    args = parser.parse_args(argv)
    if not (args.config or args.migrate_calendar).is_file() or (args.env_file and not args.env_file.is_file()):
        parser.error("Configuration and supplied environment files must exist")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    directory = args.install_dir or Path("/srv/weatherproxy" if args.mode == "systemd" else "./weather-proxy-install")
    if args.mode == "systemd" and directory.is_symlink():
        parser.error("Use a real WeatherProxy installation directory")
    directory = directory.resolve()
    if args.mode == "systemd" and not args.dry_run and os.geteuid() != 0:
        parser.error("systemd installation requires root")
    if any(char in str(directory) for char in "\n\r%"):
        parser.error("Installation path contains unsupported characters")
    migration_directory = None
    if args.activate_calendar and not args.migrate_calendar:
        parser.error("--activate-calendar requires --migrate-calendar")
    if args.activate_calendar and not args.start and args.mode != "proxmox":
        parser.error("--activate-calendar requires --start; alternatively activate the prepared plan later")
    if args.migrate_calendar:
        if args.latitude is None or args.longitude is None or not args.timezone or not args.proxy_url:
            parser.error("Migration requires --latitude, --longitude, --timezone, and --proxy-url")
        sys.path.insert(0, str(ROOT / "server"))
        try:
            from weather_proxy.migrate import build_plan, write_plan, activate
        except ModuleNotFoundError:
            parser.error("Migration requires PyYAML/requests: run this installer with a trusted Python, or use weather-proxy migrate-calendar from the installed proxy package")
        if not args.replace_config and any((directory / name).exists() for name in ("weather-proxy.yaml", "weather.env")):
            parser.error("Proxy config already exists; select a new install directory or explicitly use --replace-config")
        migration_directory = (args.migration_dir or directory / "migration").resolve()
        try:
            plan = build_plan(args.migrate_calendar, latitude=args.latitude, longitude=args.longitude,
                timezone_name=args.timezone, proxy_url=args.proxy_url, location_id=args.location_id,
                env_path=args.env_file, netatmo_user_id=args.netatmo_user_id,
                netatmo_device_id=args.netatmo_device_id, token_path=args.token_file, mqtt_broker=args.mqtt_broker)
            if args.mode == "systemd":
                plan["proxy"]["server"]["host"] = "127.0.0.1"
            write_plan(plan, migration_directory, args.dry_run)
        except ValueError as exc:
            parser.error(str(exc))
        args.config, args.env_file = migration_directory / "weather-proxy.yaml", migration_directory / "weather.env"
    if args.mode == "proxmox":
        command = [sys.executable, str(ROOT / "bin/install_proxmox.py"), "--component", "weather-proxy",
                   "--proxy-config", str(args.config.resolve())]
        for key in ("ctid", "storage", "tag"):
            if getattr(args, key) is not None:
                command.extend([f"--{key}", str(getattr(args, key))])
        if args.env_file:
            command.extend(["--proxy-env-file", str(args.env_file.resolve())])
        if args.dry_run:
            command.append("--dry-run")
        if args.yes:
            command.append("--yes")
        if args.dry_run and args.migrate_calendar:
            print("Would deploy the generated proxy configuration through the Proxmox OCI installer")
            if args.activate_calendar:
                print("Would verify proxy readiness and switch the calendar after deployment")
            return 0
        result = subprocess.run(command, check=False).returncode
        if result == 0 and args.activate_calendar:
            activate(migration_directory, verify_url=args.verify_url, wait_seconds=args.migration_timeout)
        return result
    def run(command):
        print(shlex.join(map(str, command)))
        if not args.dry_run:
            # Installed code must be readable by the runtime UID even when the
            # invoking root shell uses umask 077; secrets use explicit 0600.
            subprocess.run(list(map(str, command)), check=True, umask=0o022)
    if args.mode == "systemd":
        if directory == Path("/") or not directory.parent.is_dir():
            parser.error("Choose a dedicated installation directory under a trusted parent")
        if not args.dry_run:
            if not Path("/usr/bin/setfacl").is_file():
                if not shutil.which("apt-get"):
                    parser.error("Install the acl package before native WeatherProxy setup")
                run(["apt-get", "install", "-y", "--no-install-recommends", "acl"])
            directory.mkdir(mode=0o700, exist_ok=True)
            os.chown(directory, 0, 0)
            os.chmod(directory, 0o700)
            for name in ("data", "private", "releases", "weather.env", "weather-proxy.yaml"):
                if (directory / name).is_symlink():
                    parser.error(f"Refusing a symbolic link at {name}")
    # Config must use /data in OCI images and the persistent data/ directory in
    # native installs. Validate through the installed runtime before starting.
    for source, filename in ((args.config, "weather-proxy.yaml"), (args.env_file, "weather.env")):
        destination = directory / filename
        if source is None:
            continue
        if destination.exists() and source.resolve() == destination:
            continue
        if destination.exists() and not args.replace_config:
            print(f"Preserving {destination}; use --replace-config to replace explicitly")
            continue
        if destination.exists() and args.replace_config and not args.dry_run:
            backup = destination.with_name(destination.name + ".bak")
            write_file(backup, destination.read_text(), False)
        write_file(destination, "" if args.dry_run else source.read_text(), args.dry_run)
    if args.mode == "systemd":
        # Re-running updates the package but preserves state, config and secrets.
        if args.dry_run or subprocess.run(["id", "weatherproxy"], capture_output=True).returncode:
            run(["useradd", "--system", "--user-group", "--home-dir", directory, "--shell", "/usr/sbin/nologin", "weatherproxy"])
        # Only the worker should read provider credentials. Keep the files
        # administrator-owned even outside the systemd sandbox.
        if args.dry_run or subprocess.run(["getent", "group", "weatherproxy-config"], capture_output=True).returncode:
            run(["groupadd", "--system", "weatherproxy-config"])
        if args.dry_run or "weatherproxy-config" not in subprocess.check_output(
                ["id", "-Gn", "weatherproxy"], text=True).split():
            run(["usermod", "-aG", "weatherproxy-config", "weatherproxy"])
        if args.dry_run or subprocess.run(["id", "weatherproxy-web"], capture_output=True).returncode:
            run(["useradd", "--system", "--gid", "weatherproxy", "--no-create-home",
                 "--shell", "/usr/sbin/nologin", "weatherproxy-web"])
        release = uuid.uuid4().hex
        releases = directory / "releases"
        runtime = releases / release
        run(["install", "-d", "-m", "0755", "-o", "root", "-g", "root", releases])
        run(["chown", "root:weatherproxy", directory])
        # Services need to traverse this directory, never list its contents.
        run(["chmod", "0710", directory])
        run(["python3", "-m", "venv", runtime])
        with tempfile.TemporaryDirectory(prefix="weather-proxy-") as build:
            stage = Path(build)
            if not args.dry_run:
                stage_proxy(stage)
            run([runtime / "bin/python3", "-I", "-m", "pip", "install",
                 "-c", stage / "proxy-constraints.txt", stage])
        # Leave an active installation accessible until the coordinated restart.
        # The worker restricts existing data before migration and grants the web ACL last.
        data = directory / "data"
        if args.dry_run or not data.exists():
            run(["install", "-d", "-m", "0700", "-o", "weatherproxy", "-g", "weatherproxy", data])
        else:
            run(["chown", "weatherproxy:weatherproxy", data])
        run(["install", "-d", "-m", "0700", "-o", "weatherproxy", "-g", "weatherproxy", directory / "private"])
        for name in ("weather-proxy.yaml", "weather.env"):
            file = directory / name
            if args.dry_run or file.exists():
                run(["chown", "root:weatherproxy-config", file])
                run(["chmod", "0640", file])
        validate = ["runuser", "-u", "weatherproxy", "--", "env",
                    f"WEATHER_PROXY_ENV_FILE={directory}/weather.env",
                    f"WEATHER_PROXY_STORAGE_PATH={directory}/data/weather-proxy.sqlite3",
                    f"WEATHER_PROXY_SHARED_CACHE={directory}/data/weather-proxy.sqlite3",
                    f"WEATHER_PROXY_TOKEN_PATH={directory}/private/tokens.sqlite3",
                    runtime / "bin/python3", "-I", "-m", "weather_proxy"]
        config_args = ["--config", directory / "weather-proxy.yaml"]
        run([*validate, "check", *config_args])
        # Prepare before activation, while the old token owner is stopped.
        if args.start:
            for unit in ("weather-proxy-web", "weather-proxy-worker"):
                if not args.dry_run and subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0:
                    run(["systemctl", "stop", unit])
        if not args.dry_run:
            link = directory / "venv"
            if link.exists() and not link.is_symlink():
                link.rename(directory / ("legacy-venv-" + release))
            staging = directory / (".venv-" + release)
            staging.symlink_to(runtime)
            os.replace(staging, link)
        for command in ("web", "worker"):
            write_file(Path(f"/etc/systemd/system/weather-proxy-{command}.service"),
                       systemd_unit(directory, command, release), args.dry_run, 0o644)
        run(["systemctl", "daemon-reload"])
        run(["systemctl", "enable", "weather-proxy-web", "weather-proxy-worker"])
        if args.start:
            run(["systemctl", "restart", "weather-proxy-worker", "weather-proxy-web"])
            if not args.dry_run:
                verify_worker(directory, release)
    else:
        image = "weatherproxy:local" if args.build else args.image
        if args.mode == "oci":
            if args.build:
                run(["podman", "build", "-f", ROOT / "Dockerfile.weatherproxy", "-t", image, ROOT])
            else:
                run(["podman", "pull", image])
            run(["podman", "save", "--format", "oci-archive", "--output", directory / "weather-proxy.oci.tar", image])
            write_file(directory / "mounts.json", json.dumps({"image": image, "config": "/config", "data": "/data", "uid": 10001, "port": 8090}, indent=2), args.dry_run)
        else:
            from ipaddress import ip_address
            address = ip_address(args.bind)
            bind = f"[{address}]" if address.version == 6 else str(address)
            compose = compose_config(directory, image, args.port, args.build, args.mode, bind)
            write_file(directory / "compose.yaml", json.dumps(compose, indent=2), args.dry_run, 0o644)
            # Bind data under the matching runtime UID; no world-readable secrets.
            if not args.dry_run:
                # Give the configured runtime UID private access to its mount;
                # no directory access is needed for other host/container users.
                if os.geteuid() == 0:
                    os.chown(directory, 10001, 10001)
                os.chmod(directory, 0o700)
                (directory / "data").mkdir(mode=0o700, exist_ok=True)
                for filename in ("weather-proxy.yaml", "weather.env"):
                    path = directory / filename
                    if path.exists() and os.geteuid() == 0:
                        os.chown(path, 10001, 10001)
                if os.geteuid() == 0:
                    os.chown(directory / "data", 10001, 10001)
            command = [args.mode, "compose", "-f", directory / "compose.yaml"]
            run([*command, "config", "--quiet"])
            if args.build:
                run([*command, "build"])
            else:
                run([*command, "pull"])
            run([*command, "run", "--rm", "weather-proxy", "check"])
            if args.start:
                run([*command, "up", "-d", "--no-build", "--force-recreate"])
    print(f"WeatherProxy deployment prepared in {directory}")
    if args.activate_calendar:
        if args.dry_run:
            print("Would verify proxy readiness, back up and switch the calendar configuration")
        else:
            activate(migration_directory, verify_url=args.verify_url, wait_seconds=args.migration_timeout)
    elif migration_directory:
        print(f"Calendar unchanged. Activate after deployment with: weather-proxy migrate-calendar --output-dir {migration_directory} --activate")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

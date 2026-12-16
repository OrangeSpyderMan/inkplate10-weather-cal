"""Private, resumable transition from a direct calendar to a managed proxy."""

import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

from weather_proxy.config import read_environment
from weather_proxy.migrate import activate, build_plan, fingerprint, private_write, write_plan


NATIVE_PROXY = Path("/srv/weatherproxy")


def calendar_environment(path, token, compose):
    original = path.read_text() if path.exists() else ""
    lines = [line for line in original.splitlines()
             if not line.partition("=")[0].strip().startswith(
                 ("WEATHER_API_KEY", "NETATMO_", "WEATHER_PROXY_TOKEN", "COMPOSE_FILE"))]
    lines.append("WEATHER_PROXY_TOKEN=" + json.dumps(token))
    if compose:
        lines.append("COMPOSE_FILE=docker-compose.yml:.weathercal-migration/compose.json")
    return "\n".join(lines) + "\n"


def finish_cutover(work, source, env):
    """Complete an interrupted YAML/environment pair only for the verified plan."""
    pending = work / "pending.json"
    if not pending.is_file():
        return
    plan = work / "plan"
    metadata = json.loads((plan / "migration.json").read_text())
    target = json.loads(pending.read_text())
    previous = source.with_name(source.name + ".direct-provider.bak")
    if (str(source.resolve()) != metadata["source"] or str(env.resolve()) != metadata["env_file"]
            or fingerprint(source) != target["yaml"] or not previous.is_file()
            or fingerprint(previous) != metadata["source_sha256"]):
        raise ValueError("Calendar changed during cutover. Check the migration plan before continuing.")
    if fingerprint(env) != target["env"]:
        if fingerprint(env) != metadata["env_file_sha256"]:
            raise ValueError("Environment changed during cutover. Check the migration plan before continuing.")
        token = read_environment(plan / "weather.env")["WEATHER_PROXY_CALENDAR_TOKEN"]
        content = calendar_environment(env, token, target["compose"])
        if hashlib.sha256(content.encode()).hexdigest() != target["env"]:
            raise ValueError("Pending calendar credentials changed. Review the migration plan.")
        backup = env.with_name(env.name + ".direct-provider.bak")
        if backup.exists():
            if fingerprint(backup) != metadata["env_file_sha256"]:
                raise ValueError("The previous calendar environment backup does not match the migration plan.")
        else:
            private_write(backup, env.read_bytes().decode())
        private_write(env, content)
    pending.unlink()


def managed_compose(root, work, mode):
    # The calendar sees only the API. Operator secrets are mounted in the proxy alone.
    runtime = work / "proxy"
    runtime.mkdir(exist_ok=True, mode=0o700)
    for name in ("weather.env", "weather-proxy.yaml"):
        private_write(runtime / name, (work / "plan" / name).read_text())
    data = work / "data"
    data.mkdir(exist_ok=True, mode=0o700)
    uid, gid = os.getuid() or 10001, os.getgid() or 10001
    if not os.getuid():
        for path in (runtime, *runtime.iterdir(), data):
            os.chown(path, uid, gid)
    service = {
        "build": {"context": ".", "dockerfile": "Dockerfile.weatherproxy"},
        "init": True, "restart": "unless-stopped",
        "user": f"{uid}:{gid}", "ports": ["127.0.0.1:8090:8090"],
        "volumes": ["./.weathercal-migration/proxy:/config:ro",
                    "./.weathercal-migration/data:/data:rw"],
    }
    if mode == "podman":
        service["volumes"] = [mount + ",Z" for mount in service["volumes"]]
        if os.getuid():
            service["userns_mode"] = "keep-id"
    private_write(work / "compose.json", json.dumps({"services": {"weather-proxy": service}}, indent=2))


def seed_config(directory, settings, answers):
    source, env = directory / "calendar.yaml", directory / "calendar.env"
    private_write(source, settings)
    variables = {key.upper(): value for key, value in answers.items()
                 if key == "weather_api_key" or key.startswith("netatmo_") and key != "netatmo_enabled"}
    private_write(env, "".join(f"{key}={json.dumps(value)}\n" for key, value in variables.items()))
    return source, env


def provision(*, root, native, work, source, env, proxy_url, compose, managed, mode,
              station, options, settings=None, answers=None):
    fresh = settings is not None
    plan_dir = work / "plan"
    resume = (plan_dir / "migration.json").is_file()
    if native and not resume and (NATIVE_PROXY / "weather-proxy.yaml").exists():
        raise ValueError("A local proxy already exists. Configure a shared location or migrate it separately.")
    work.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not resume:
        if fresh:
            source, env = seed_config(work, settings, answers)
        kwargs = dict(options, proxy_url=proxy_url, env_path=env)
        # Preflight before downtime. Read the token again after stopping its owner.
        plan = build_plan(source, **kwargs)
        google = plan["calendar"].get("google", {})
        if not native and any(google.get(key) and not str(google[key]).startswith("$" + "{")
                              for key in ("apikey", "staticmaps_mapid")):
            raise ValueError("Move inline Google credentials to .env before upgrading Compose")
        station = "netatmo" in plan["proxy"]["accounts"]
        if not native:
            subprocess.run([*compose, "build", "inkplate"], check=True, cwd=root)
        if not fresh and source.with_name(source.name + ".direct-provider.bak").exists():
            raise ValueError("A direct-provider backup already exists. Review the existing cutover first.")
        if not fresh:
            if native:
                subprocess.run(["systemctl", "stop", "inkplate-producer"], check=True)
            else:
                subprocess.run([*compose, "stop", "producer"], check=True, cwd=root)
                if station:
                    token = work / "latest-token.json"
                    subprocess.run([*compose, "cp", "producer:/srv/inkplate/server/data/netatmo-token.json",
                                    str(token)], check=True, cwd=root)
                    kwargs["token_path"] = token
            plan = build_plan(source, **kwargs)
        # Provider credentials are never needed by a browser or renderer.
        token = secrets.token_urlsafe(32)
        plan["secrets"]["WEATHER_PROXY_TOKEN"] = secrets.token_urlsafe(32)
        plan["secrets"]["WEATHER_PROXY_CALENDAR_TOKEN"] = token
        plan["proxy"]["calendar_access"] = {
            "token": "${WEATHER_PROXY_CALENDAR_TOKEN}", "locations": [options["location_id"]]}
        plan["proxy"]["api_token"] = "${WEATHER_PROXY_TOKEN}"
        plan["proxy"]["server"]["host"] = "127.0.0.1" if native else "0.0.0.0"
        plan["calendar"]["weather"]["token"] = "${WEATHER_PROXY_TOKEN}"
        write_plan(plan, plan_dir)
        if fresh:
            env.unlink()
    else:
        metadata = json.loads((plan_dir / "migration.json").read_text())
        if metadata["source"] != str((work / "calendar.yaml" if fresh else source).resolve()):
            raise ValueError("A different installation already owns this migration plan")
        if metadata["location_id"] != options["location_id"]:
            raise ValueError("Resume with the original location ID")
        token = read_environment(plan_dir / "weather.env")["WEATHER_PROXY_CALENDAR_TOKEN"]
        print("Resuming the existing plan. Preserving proxy credentials and cached observations.")
    if native:
        command = [sys.executable, str(root / "bin/install_weather_proxy.py"), "--mode", "systemd",
                   "--config", str(plan_dir / "weather-proxy.yaml"),
                   "--env-file", str(plan_dir / "weather.env"), "--start"]
        if not fresh or answers.get("start_now", True):
            subprocess.run(command, check=True)
        else:
            subprocess.run(command[:-1], check=True)
    else:
        if not (work / "compose.json").exists():
            managed_compose(root, work, mode)
        subprocess.run([*managed, "build", "weather-proxy"], check=True, cwd=root)
        if not fresh:
            subprocess.run([*managed, "up", "-d", "--no-build", "weather-proxy"], check=True, cwd=root)
    if not fresh:
        print("Checking forecast coverage and configured station observations before cutover.")
        content = calendar_environment(env, token, not native)
        private_write(work / "pending.json", json.dumps({
            "yaml": fingerprint(plan_dir / "calendar-proxy.yaml"),
            "env": hashlib.sha256(content.encode()).hexdigest(), "compose": not native}))
        activate(plan_dir, verify_url="http://127.0.0.1:8090", wait_seconds=180, resume=resume)
        finish_cutover(work, source, env)
    return token

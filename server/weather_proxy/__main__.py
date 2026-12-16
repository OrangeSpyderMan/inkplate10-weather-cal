import argparse
import logging
import json
from pathlib import Path
import tempfile
import uuid
import os
import signal
import subprocess
import sys
import threading

from .config import load_config, load_environment, web_configuration
from .storage import open_storage
from .worker import Worker


WEB_USER = "weatherproxy-web"


def grant_web_access(cache, web_config):
    """Expose the sanitized files only after token migration and WAL truncation."""
    # SQLite creates and removes journal files. Grant directory access last so a
    # failed migration or ACL update leaves the cache inaccessible to the web user.
    for path, owner, web in ((cache, "rw-", "rw-"), (web_config, "rw-", "r--"),
                             (cache.parent, "rwx", "-wx")):
        acl = f"u::{owner},u:{WEB_USER}:{web},g::---,o::---"
        subprocess.run(["/usr/bin/setfacl", "--set", acl, "--", str(path)], check=True)


def main():
    if sys.argv[1:2] == ["migrate-calendar"]:
        from .migrate import main as migrate_calendar
        return migrate_calendar(sys.argv[2:])
    parser = argparse.ArgumentParser(description="WeatherProxy forecast and observation service")
    parser.epilog = "Prepare or activate a calendar migration with: weather-proxy migrate-calendar --help"
    parser.add_argument("command", choices=("serve", "web", "worker", "check", "prepare-web", "webhooks", "register-webhook"), nargs="?", default="serve")
    parser.add_argument("--config")
    parser.add_argument("--account")
    parser.add_argument("--url")
    args = parser.parse_args()
    if not os.environ.get("WEATHER_PROXY_WEB_ONLY"):
        load_environment(os.environ.get("WEATHER_PROXY_ENV_FILE", "/config/weather.env"))
    config = load_config(args.config)
    if args.command == "serve":
        # A previous process with the same image digest cannot satisfy readiness.
        os.environ["WEATHER_PROXY_INSTANCE"] = uuid.uuid4().hex
    if args.command in ("serve", "prepare-web", "worker", "webhooks", "register-webhook"):
        cache = Path(config["storage"]["path"])
        native = args.command == "prepare-web" and bool(os.environ.get("WEATHER_PROXY_SHARED_CACHE"))
        if native:
            if str(cache) != os.environ["WEATHER_PROXY_SHARED_CACHE"]:
                parser.error("Native cache path does not match the service configuration")
            # Withdraw earlier ACLs before opening a legacy database.
            os.chmod(cache.parent, 0o700)
            if cache.exists():
                os.chmod(cache, 0o600, follow_symlinks=False)
        store = open_storage(config["storage"])
        private = os.environ.setdefault("WEATHER_PROXY_TOKEN_PATH", str(cache.with_suffix(".tokens.sqlite3")))
        if Path(private).resolve() == cache.resolve():
            parser.error("Token storage must be separate from the shared cache")
        store.migrate_tokens(open_storage({"path": private}))
    if args.command in ("serve", "prepare-web"):
        config.setdefault("server", {}).setdefault("host", os.environ.get("WEATHER_PROXY_BIND", "127.0.0.1"))
        web_path = cache.parent / "weather-web.json"
        with tempfile.NamedTemporaryFile("w", dir=cache.parent, delete=False) as handle:
            json.dump(web_configuration(config), handle)
        os.replace(handle.name, web_path)
        if native:
            grant_web_access(cache, web_path)
        if args.command == "prepare-web":
            return 0
    if args.command == "check":
        print(f"Valid configuration: {len(config['locations'])} locations")
        return 0
    if args.command == "web":
        if args.config:
            os.environ["WEATHER_PROXY_CONFIG"] = os.path.abspath(args.config)
        server = config.get("server", {})
        host = server.get("host", os.environ.get("WEATHER_PROXY_BIND", "127.0.0.1"))
        host = f"[{host}]" if ":" in host else host
        argv = [sys.executable, "-m", "gunicorn", "--bind", f"{host}:{server.get('port', 8090)}",
                "--workers", str(server.get("workers", 1)), "--threads", str(server.get("threads", 4)),
                "--access-logfile", "-", "weather_proxy.api:create_app()"]
        os.execv(sys.executable, argv)
    if args.command == "serve":
        web_env = {key: os.environ[key] for key in ("PATH", "LANG", "WEATHER_PROXY_RELEASE", "WEATHER_PROXY_INSTANCE")
                   if key in os.environ}
        web_env["WEATHER_PROXY_WEB_ONLY"] = "1"
        children = [
            subprocess.Popen([sys.executable, "-m", "weather_proxy", "worker",
                              *(["--config", args.config] if args.config else [])]),
            subprocess.Popen([sys.executable, "-m", "weather_proxy", "web",
                              "--config", str(web_path)], env=web_env),
        ]
        stopping = threading.Event()
        def stop(*unused):
            stopping.set()
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        result = 0
        try:
            while not stopping.wait(.5):
                exited = [child.poll() for child in children if child.poll() is not None]
                if exited:
                    result = exited[0] or 1
                    break
        finally:
            for child in children:
                if child.poll() is None:
                    child.terminate()
            for child in children:
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        return result
    if args.command in ("webhooks", "register-webhook"):
        if args.account not in config["accounts"] or config["accounts"][args.account]["provider"] != "netatmo":
            parser.error("--account must name a Netatmo account")
        if args.command == "register-webhook" and (not args.url or not args.url.startswith("https://")):
            parser.error("--url must be a public HTTPS callback")
        from weather.http import request_budget
        worker = Worker(config, store)
        if not store.lease("worker", worker.owner, worker.clock(), 300):
            parser.error("Stop the worker before changing registration or refreshing tokens")
        try:
            with request_budget(lambda: worker.guard(args.account)):
                provider = worker.netatmo(args.account)
                existing = provider.webhooks()
                if args.command == "webhooks":
                    print(existing)
                else:
                    if not any(item.get("url") == args.url for item in existing.get("body", [])):
                        provider.webhooks(args.url)
                    print("Webhook registered")
        finally:
            worker.close()
        return 0
    from .mqtt import Publisher
    publisher = Publisher(config["mqtt"]) if config.get("mqtt", {}).get("enabled") else None
    worker = Worker(config, store, publisher)
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *unused: stopping.set())
    signal.signal(signal.SIGINT, lambda *unused: stopping.set())
    logging.basicConfig(level=logging.INFO)
    try:
        while not stopping.is_set():
            worker.tick()
            stopping.wait(2)
    finally:
        worker.close()
        if publisher:
            publisher.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

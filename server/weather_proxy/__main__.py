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
        store = open_storage(config["storage"])
        cache = Path(config["storage"]["path"])
        native_vault = cache.parent.parent / "private/tokens.sqlite3"
        default_vault = native_vault if native_vault.is_file() else cache.with_suffix(".tokens.sqlite3")
        private = os.environ.setdefault("WEATHER_PROXY_TOKEN_PATH", str(default_vault))
        if Path(private).resolve() == cache.resolve():
            parser.error("Token storage must be separate from the shared cache")
        store.migrate_tokens(open_storage({"path": private}))
    if args.command in ("serve", "prepare-web"):
        config.setdefault("server", {}).setdefault("host", os.environ.get("WEATHER_PROXY_BIND", "127.0.0.1"))
        web_path = cache.parent / "weather-web.json"
        with tempfile.NamedTemporaryFile("w", dir=cache.parent, delete=False) as handle:
            json.dump(web_configuration(config), handle)
            if os.environ.get("WEATHER_PROXY_SHARED_CACHE"):
                os.fchmod(handle.fileno(), 0o640)
        os.replace(handle.name, web_path)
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

import hashlib
import hmac
import json
import logging
import os
import copy
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

from artifacts import ArtifactStore
from output_profiles import load_exported_output_profiles


SERVER_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = SERVER_DIR / "data"
DEFAULT_PWA_DIR = SERVER_DIR / "views" / "pwa"
DEFAULT_STATUS_DIR = SERVER_DIR / "views" / "status"


def create_app(
    data_dir=None,
    pwa_dir=None,
    status_dir=None,
    legacy_calendar_served=None,
    output_profiles=None,
    default_output_profile=None,
):
    if output_profiles is None or default_output_profile is None:
        configured_profiles, configured_default = load_exported_output_profiles()
        output_profiles = output_profiles or configured_profiles
        default_output_profile = default_output_profile or configured_default

    app = Flask(__name__)
    app.config["ARTIFACT_STORE"] = ArtifactStore(
        data_dir or os.environ.get("INKPLATE_DATA_DIR", DEFAULT_DATA_DIR), read_only=True
    )
    app.config["PWA_DIR"] = Path(pwa_dir or DEFAULT_PWA_DIR)
    app.config["STATUS_DIR"] = Path(status_dir or DEFAULT_STATUS_DIR)
    app.config["LEGACY_CALENDAR_SERVED"] = legacy_calendar_served
    app.config["OUTPUT_PROFILES"] = output_profiles
    app.config["DEFAULT_OUTPUT_PROFILE"] = default_output_profile
    register_routes(app)
    return app


def _producer_problem(store):
    try:
        status = store.read_status()
    except FileNotFoundError:
        # Legacy artifact-only deployments have no producer status file.
        return None
    except (OSError, ValueError):
        return "invalid_status"

    try:
        producer = status["producer"]
        state = producer["state"]
        if state == "completed":
            return None  # One-shot runs have no scheduled refresh.
        if state not in ("ready", "refreshing"):
            return "degraded" if state == "degraded" else "not_ready"
        if not producer.get("last_success_at"):
            return "not_ready"
        success = datetime.fromisoformat(producer["last_success_at"])
        failure = producer.get("last_failure_at")
        if failure and datetime.fromisoformat(failure) > success:
            return "degraded"  # A retry in progress has not recovered yet.
        age = (datetime.now(timezone.utc) - success).total_seconds()
        if age > 2 * producer["refresh_interval_seconds"] + 120:
            return "overdue"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "invalid_status"
    return None


def register_routes(app):
    @app.before_request
    def operator_access():
        if request.endpoint not in ("server_status", "status_page", "status_css", "status_js"):
            return None
        password = os.environ.get("INKPLATE_STATUS_PASSWORD")
        if not password:
            abort(404)
        auth = request.authorization
        if not (auth and auth.type == "basic" and auth.username == "operator"
                and hmac.compare_digest((auth.password or "").encode(), password.encode())):
            return "", 401, {"WWW-Authenticate": 'Basic realm="WeatherCal operator"'}

    def public_fields(value, fields):
        return {key: value[key] for key in fields if key in value and
                isinstance(value[key], (str, float, int, bool))}

    def proxy_response(name=None):
        url = os.environ.get("WEATHER_PROXY_URL")
        allowed = set(json.loads(os.environ.get("INKPLATE_VIEW_LOCATIONS", "[]")))
        if not url or not allowed or (name is not None and name not in allowed):
            abort(404)
        path = "locations" if name is None else f"locations/{quote(name, safe='')}/weather"
        token = os.environ.get("WEATHER_PROXY_TOKEN")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        units = request.args.get("units", "metric")
        if units not in ("metric", "imperial"):
            abort(400)
        try:
            upstream = requests.get(f"{url.rstrip('/')}/api/v1/{path}", headers=headers,
                                    params={"units": units}, timeout=10, allow_redirects=False)
            try:
                if upstream.status_code != 200:
                    return jsonify(error="WeatherProxy unavailable"), 503
                data = json.loads(upstream.content)
            finally:
                upstream.close()
            if name is None:
                payload = {"locations": [
                    public_fields(loc, ("id", "name", "latitude", "longitude"))
                    for loc in data["locations"] if loc["id"] in allowed]}
            else:
                if data["location"]["id"] != name:
                    raise ValueError("Wrong location")
                current = data["current"]
                visible = public_fields(current, ("humidity",))
                for field in ("temperature", "wind"):
                    if current.get(field):
                        visible[field] = public_fields(current[field], ("value", "unit"))
                payload = {
                    "current": visible, "forecast": public_fields(data["forecast"], ("stale",)),
                    "measurement_metadata": {
                        key: public_fields(value, ("observed_at", "stale"))
                        for key, value in data["measurement_metadata"].items() if key in visible},
                }
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
            return jsonify(error="WeatherProxy unavailable"), 503
        response = jsonify(payload)
        response.cache_control.private = True
        response.cache_control.no_cache = True
        response.set_etag(hashlib.sha256(response.get_data()).hexdigest())
        return response.make_conditional(request)

    @app.get("/api/v1/locations")
    def proxy_locations():
        return proxy_response()

    @app.get("/api/v1/locations/<name>/weather")
    def proxy_weather(name):
        return proxy_response(name)

    @app.get("/api/v1/health")
    def health():
        return jsonify({"status": "ok"})

    @app.get("/api/v1/ready")
    def ready():
        store = _store(app)
        snapshot_exists = store.snapshot_path.is_file()
        output_status = store.output_status(_profiles(app))
        cycle_complete = all(output_status.values())
        problem = _producer_problem(store)
        ready = snapshot_exists and cycle_complete and problem is None
        response = {
            "status": "ready" if ready else "not_ready",
            "snapshot": snapshot_exists,
            "outputs": output_status,
            "producer_cycle_complete": cycle_complete,
        }
        if problem:
            response["producer_problem"] = problem
        return jsonify(response), 200 if ready else 503

    @app.get("/api/v1/weather")
    def weather():
        path = _store(app).snapshot_path
        if not path.is_file():
            return jsonify({"error": "weather snapshot is not available"}), 503

        try:
            with path.open(encoding="utf-8") as snapshot_file:
                payload = json.load(snapshot_file)
                stat = os.fstat(snapshot_file.fileno())
        except (OSError, json.JSONDecodeError):
            logging.getLogger("server").exception(
                "Failed to read weather snapshot from %s", path
            )
            return jsonify({"error": "weather snapshot is not available"}), 503

        response = jsonify(payload)
        response.last_modified = datetime.fromtimestamp(
            stat.st_mtime,
            tz=timezone.utc,
        )
        response.cache_control.no_cache = True
        response.set_etag(
            f"{stat.st_mtime_ns}-{stat.st_size}",
            weak=True,
        )
        return response.make_conditional(request)

    @app.get("/api/v1/status")
    def server_status():
        store = _store(app)
        try:
            payload = store.read_status()
        except (OSError, TypeError, json.JSONDecodeError):
            return jsonify(
                {
                    "schema_version": "1.0",
                    "status": "unavailable",
                    "error": "server status is not available",
                }
            ), 503

        payload = copy.deepcopy(payload)
        output_status = store.output_status(_profiles(app))
        snapshot_exists = store.snapshot_path.is_file()
        payload["readiness"] = {
            "snapshot": snapshot_exists,
            "outputs": output_status,
            "producer_cycle_complete": (
                snapshot_exists and all(output_status.values())
            ),
        }
        try:
            diagnostic_artifact = ArtifactStore(
                os.environ.get("INKPLATE_DIAGNOSTICS_DIR", store.root)
            ).read_diagnostic()
        except (OSError, TypeError, json.JSONDecodeError):
            diagnostic_artifact = {}
        diagnostics = diagnostic_artifact.get("diagnostics", [])
        if not isinstance(diagnostics, list):
            diagnostics = []
        diagnostics = [
            diagnostic
            for diagnostic in diagnostics
            if isinstance(diagnostic, dict)
        ]
        payload["inkplate"] = {
            "recent_diagnostics": diagnostics,
        }
        return jsonify(payload)

    @app.get("/outputs/<profile>/<filename>")
    def output(profile, filename):
        return _send_output(
            app,
            profile,
            filename,
            as_attachment=False,
        )

    @app.get("/api/v1/outputs/<profile_name>/status")
    def output_status(profile_name):
        profile = _profiles(app).get(profile_name)
        if profile is None:
            abort(404)

        store = _store(app)
        if not store.output_status({profile_name: profile})[profile_name]:
            return jsonify({"error": "output is not available"}), 503

        try:
            with store.ready_path.open(encoding="utf-8") as ready_file:
                ready = json.load(ready_file)
            output = ready["outputs"][profile_name]
            sha256 = output["sha256"]
            generated_at = ready["generated_at"]
        except (KeyError, OSError, TypeError, json.JSONDecodeError):
            return jsonify({"error": "output is not available"}), 503

        return jsonify(
            {
                "profile": profile.name,
                "filename": profile.filename,
                "url": f"/outputs/{profile.name}/{profile.filename}",
                "generated_at": generated_at,
                "sha256": sha256,
            }
        )

    @app.get("/calendar.png")
    def legacy_calendar_output():
        response = _send_default_output(app, as_attachment=True)
        callback = app.config.get("LEGACY_CALENDAR_SERVED")
        if callback is not None:
            callback()
        return response

    @app.get("/")
    @app.get("/app")
    @app.get("/app/")
    @app.get("/app/index.html")
    def pwa():
        return send_from_directory(app.config["PWA_DIR"], "index.html")

    @app.get("/app.css")
    def pwa_css():
        return send_from_directory(app.config["PWA_DIR"], "app.css")

    @app.get("/app.js")
    def pwa_js():
        return send_from_directory(app.config["PWA_DIR"], "app.js")

    @app.get("/manifest.webmanifest")
    def pwa_manifest():
        return send_from_directory(
            app.config["PWA_DIR"],
            "manifest.webmanifest",
            mimetype="application/manifest+json",
        )

    @app.get("/sw.js")
    def pwa_service_worker():
        return send_from_directory(
            app.config["PWA_DIR"],
            "sw.js",
            mimetype="application/javascript",
        )

    @app.get("/icons/<path:filename>")
    def pwa_icon(filename):
        return send_from_directory(app.config["PWA_DIR"] / "icons", filename)

    @app.get("/favicon.ico")
    def favicon():
        return send_from_directory(
            app.config["PWA_DIR"] / "icons",
            "weathercal-favicon.ico",
            mimetype="image/x-icon",
        )

    @app.get("/apple-touch-icon.png")
    @app.get("/apple-touch-icon-precomposed.png")
    def apple_touch_icon():
        return send_from_directory(
            app.config["PWA_DIR"] / "icons",
            "weathercal-icon-192.png",
            mimetype="image/png",
        )

    @app.get("/app/calendar.png")
    def legacy_pwa_calendar_output():
        return _send_default_output(app, as_attachment=False)

    @app.get("/status")
    @app.get("/status/")
    def status_page():
        return send_from_directory(app.config["STATUS_DIR"], "index.html")

    @app.get("/status.css")
    def status_css():
        return send_from_directory(app.config["STATUS_DIR"], "status.css")

    @app.get("/status.js")
    def status_js():
        return send_from_directory(app.config["STATUS_DIR"], "status.js")


def _store(app):
    return app.config["ARTIFACT_STORE"]


def _profiles(app):
    return app.config["OUTPUT_PROFILES"]


def _send_default_output(app, as_attachment):
    profile = _profiles(app)[app.config["DEFAULT_OUTPUT_PROFILE"]]
    return _send_output(
        app,
        profile.name,
        profile.filename,
        as_attachment=as_attachment,
    )


def _send_output(app, profile_name, filename, as_attachment):
    profile = _profiles(app).get(profile_name)
    if profile is None or filename != profile.filename:
        abort(404)

    path = _store(app).output_path(profile.name, profile.filename)
    if not path.is_file():
        logging.getLogger("server").error("%s: no such file exists", path)
        abort(404)

    return send_file(
        path,
        mimetype="image/png",
        as_attachment=as_attachment,
        download_name=profile.filename if as_attachment else None,
        max_age=0,
        conditional=True,
    )


app = create_app()

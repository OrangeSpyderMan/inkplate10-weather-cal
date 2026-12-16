"""Cache-only HTTP reads and durable, authenticated webhook ingestion."""

import hashlib
import hmac
import json
import os
import re
import time

from flask import Flask, abort, g, jsonify, request

from .config import load_config, validate
from .state import as_of, compose, convert_units, public_location, location_signature
from .storage import open_storage


def create_app(config=None, store=None, clock=time.time):
    config = validate(config) if config is not None else load_config()
    store = store or open_storage(config.get("storage", {}))
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 256 * 1024

    @app.before_request
    def authorize():
        if request.path in ("/api/v1/health", "/api/v1/ready", "/api/v1/integrations/netatmo/webhook"):
            return
        header = request.headers.get("Authorization", "").encode()
        token = config.get("api_token")
        g.permitted = None
        if not token or hmac.compare_digest(header, f"Bearer {token}".encode()):
            return
        access = config.get("calendar_access")
        if not access or not hmac.compare_digest(header, f"Bearer {access['token']}".encode()):
            abort(401)
        g.permitted = access["locations"]
        if request.endpoint not in ("locations", "weather"):
            abort(403)

    @app.get("/api/v1/health")
    def health():
        return jsonify(status="ok")

    @app.get("/api/v1/ready")
    def readiness():
        from .state import epoch
        doc = store.get("worker/status")
        status = doc["value"] if doc else {}
        release = os.environ.get("WEATHER_PROXY_RELEASE", "development")
        instance = os.environ.get("WEATHER_PROXY_INSTANCE")
        ready = (status.get("release") == release and
                 (not instance or status.get("instance") == instance) and
                 0 <= clock() - epoch(status["last_tick_at"]) < 300)
        return jsonify(status="ready" if ready else "waiting", release=release), 200 if ready else 503

    @app.get("/api/v1/locations")
    def locations():
        return conditional({"locations": [public_location(name, location)
                            for name, location in config["locations"].items()
                            if g.permitted is None or name in g.permitted]})

    def location_data(name):
        if name not in config["locations"] or (g.permitted is not None and name not in g.permitted):
            abort(404)
        document = store.get(f"weather/{name}")
        if document is None:
            abort(503, description="Location data is not yet available")
        payload = document["value"]
        if payload.get("configuration") != location_signature(config["locations"][name]):
            abort(503, description="Waiting for data for the updated location configuration")
        units = request.args.get("units", "metric")
        if units not in ("metric", "imperial"):
            abort(400, description="units must be metric or imperial")
        # Select observations against their original forecast even if the worker
        # has stopped. No provider calls or writes are allowed on this path.
        location = config["locations"][name]
        if "_baseline" in payload:
            current = as_of(payload, location, clock())
        else:
            # Legacy cached documents are replaced on the first new worker tick.
            current = compose(store, name, location, config["accounts"], clock())
        if current is None:
            abort(503, description="Waiting for current location data")
        current.update(revision=payload["revision"], generated_at=payload["generated_at"])
        return convert_units(current, units)

    @app.get("/api/v1/locations/<name>/weather")
    def weather(name):
        data = location_data(name)
        if g.permitted is not None:
            data.pop("observations", None)
            data.pop("configuration", None)
            visible = {"temperature", "humidity", "wind", "rain", "icon", "alerts"}
            data["current"] = {k: v for k, v in data["current"].items() if k in visible}
            data["measurement_metadata"] = {
                k: {key: value for key, value in item.items() if key != "module_id"}
                for k, item in data["measurement_metadata"].items() if k in visible}
        return conditional(data)

    @app.get("/api/v1/locations/<name>/observations")
    def observations(name):
        payload = location_data(name)
        return conditional({key: payload[key] for key in
                            ("schema_version", "location", "revision", "generated_at", "units", "observations")})

    @app.get("/api/v1/status")
    def status():
        return conditional({"worker": store.get("worker/status"),
                            "jobs": store.scan("jobs/"), "webhooks": store.scan("webhook/"),
                            "mqtt": store.scan("mqtt/status/")})

    @app.post("/api/v1/integrations/netatmo/webhook")
    def webhook():
        if request.mimetype != "application/json":
            abort(415)
        raw = request.get_data()
        signature = request.headers.get("X-Netatmo-secret", "")
        if not re.fullmatch("[0-9a-f]{64}", signature):
            abort(403)
        candidates = []
        for name, account in config["accounts"].items():
            if account["provider"] != "netatmo":
                continue
            expected = hmac.new(account["client_secret"].encode(), raw, hashlib.sha256).hexdigest()
            if hmac.compare_digest(expected, signature):
                candidates.append((name, account))
        if not candidates:
            abort(403)
        try:
            payload = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except (ValueError, UnicodeDecodeError):
            abort(400)
        if not isinstance(payload, dict) or not isinstance(payload.get("push_type"), str):
            abort(400)
        candidates = [(name, account) for name, account in candidates if payload.get("user_id") == account["user_id"]]
        if len(candidates) != 1:
            abort(403)
        name, account = candidates[0]
        devices = {source["device_id"] for location in config["locations"].values()
                   for source in location.get("observations", []) if source["account"] == name}
        if payload.get("device_id") and payload["device_id"] not in devices:
            return jsonify(accepted=False)
        if payload["push_type"] not in ("device_event", "topology_changed", "home_event_changed", "webhook_activation", "webhook_deletion"):
            return jsonify(accepted=False)
        digest = hashlib.sha256(name.encode() + b"\0" + raw).hexdigest()
        # Errors propagate as 500 so Netatmo can retry; never acknowledge a lost write.
        accepted = store.enqueue(digest, name, payload, clock())
        return jsonify(accepted=accepted)

    return app


def conditional(payload):
    response = jsonify(payload)
    response.cache_control.no_cache = True
    response.cache_control.private = True
    response.vary.add("Authorization")
    response.set_etag(hashlib.sha256(response.get_data()).hexdigest())
    return response.make_conditional(request)

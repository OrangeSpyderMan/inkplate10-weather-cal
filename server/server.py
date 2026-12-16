#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import hashlib
import os
from PIL import Image
import sys
import time
import logging.config
from datetime import timedelta
from mqtt_identity import mqtt_client_id
from mqtt_publisher import MqttWeatherPublisher
from artifacts import ArtifactStore
from configuration import load_config
from producer_config import ProducerConfig, producer_enabled
from redaction import exception_text
from renderers import build_renderer
from weather.service import ForecastUnavailable
from weather.snapshot import WeatherSnapshot
from server_status import ServerStatus, sanitized_error, utc_now
from weather.service import ProviderConfigurationError as ConfigurationError
from weather.weatherproxy.weatherproxy import WeatherProxyService
from google.api import GoogleAPIService

cwd = os.path.dirname(os.path.realpath(__file__))
log = None

artifact_store = ArtifactStore(
    os.environ.get("INKPLATE_DATA_DIR", os.path.join(cwd, "data"))
)


def configure_logging(debug):
    configured_path = os.environ.get("INKPLATE_LOG_CONFIG")
    if configured_path:
        log_config_path = configured_path
    elif debug:
        log_config_path = os.path.join(cwd, "logging.dev.ini")
    else:
        log_config_path = os.path.join(cwd, "logging.ini")
    logging.config.fileConfig(log_config_path)
    return logging.getLogger("server")


def main():
    global log

    try:
        return run()
    except (ConfigurationError, KeyError) as exc:
        error = exception_text(exc)
        if log is None:
            logging.basicConfig()
            logging.getLogger("server").error("Configuration error: %s", error)
        else:
            log.error("Configuration error: %s", error)
        return 1
    except Exception as exc:
        error = exception_text(exc)
        if log is None:
            logging.basicConfig()
            logging.getLogger("server").error("Producer failed: %s", error)
        else:
            log.error("Producer failed: %s", error)
        return 1


def run():
    global log

    config_path, config = load_config()

    debug = bool(config.get("debug", False))
    log = configure_logging(debug)
    log.info(f"Loaded config from {config_path}")
    if not producer_enabled(config):
        log.info("Producer is disabled by server.enabled")
        return 0

    settings = ProducerConfig.from_config(config)
    if os.environ.get("INKPLATE_GROUP_READ") == "1":
        artifact_store.share_existing_outputs(settings.output_profiles)
    log.info(
        "Producer refresh interval: %s seconds (from %s)",
        settings.refresh_seconds,
        settings.refresh_source,
    )
    removed_temporary_files = artifact_store.cleanup_stale_temporary_files()
    if removed_temporary_files:
        log.info(
            "Removed %s stale temporary artifact files",
            len(removed_temporary_files),
        )

    output_renderers = build_output_renderers(settings.output_profiles)
    log.info(
        "Enabled output profiles: %s (default: %s)",
        ", ".join(settings.output_profiles),
        settings.default_output_profile,
    )

    weather_publisher = build_mqtt_weather_publisher(
        settings.mqtt_weather_config
    )
    status = ServerStatus(
        artifact_store,
        mode="always_on" if settings.always_on else "one_shot",
        refresh_seconds=settings.refresh_seconds,
        forecast_provider="weatherproxy",
        realtime_provider="weatherproxy",
        profiles=settings.output_profiles,
        mqtt_publisher=weather_publisher,
        metadata=None,
    )
    status.transition("starting")

    weather_svc = WeatherProxyService(
        **settings.weather_proxy_config,
        metric=settings.weather_metric,
        num_hours=settings.hourly_forecasts,
        forecast_slice_hours=settings.forecast_slice_hours,
        forecast_lead_minutes=settings.forecast_lead_minutes,
    )
    map_url = CalendarMap(settings, artifact_store.root)

    if settings.always_on:
        while True:
            if not produce_artifacts(
                weather_svc,
                settings.weather_metric,
                weather_publisher,
                map_url,
                settings.output_profiles,
                output_renderers,
                artifact_store,
                status=status,
                success_state="ready",
                next_refresh_seconds=settings.refresh_seconds,
            ):
                log.error("Sleeping for 120 seconds before retrying....")
                time.sleep(120)
                continue
            log.info(
                "Sleeping for %s seconds before refresh",
                settings.refresh_seconds,
            )
            time.sleep(settings.refresh_seconds)

    else:
        success = produce_artifacts(
            weather_svc,
            settings.weather_metric,
            weather_publisher,
            map_url,
            settings.output_profiles,
            output_renderers,
            artifact_store,
            status=status,
            success_state="completed",
        )
        return 0 if success else 1


class CalendarMap:
    """Resolve the optional background only after a successful proxy response."""

    def __init__(self, settings, root):
        self.settings = settings
        self.root = root
        self.retry_after = 0

    def resolve(self, metadata):
        settings = self.settings
        location = f"{metadata['latitude']},{metadata['longitude']}"
        key = hashlib.sha256(f"{location}/{settings.static_maps_id}".encode()).hexdigest()
        path = self.root / "maps" / f"{key}.png"
        if path.is_file():
            try:
                with Image.open(path) as image:
                    image.load()
                return path
            except (OSError, ValueError, Image.DecompressionBombError):
                path.unlink(missing_ok=True)
        if time.monotonic() >= self.retry_after:
            try:
                GoogleAPIService(settings.google_api_key).save_static_map(
                    settings.static_maps_id, location, path)
                return path
            except Exception as exc:
                log.warning("Map unavailable (%s). Continuing without a map.", type(exc).__name__)
                self.retry_after = time.monotonic() + 300
        return None


def build_weather_snapshot(weather_svc, weather_metric):
    try:
        forecast = weather_svc.fetch().validate()
    except ForecastUnavailable as exc:
        log.warning("Rendering calendar without a forecast: %s", exc)
        return WeatherSnapshot(
            daily_summary=exc.observations,
            hourly_forecasts=[],
            weather_source="weatherproxy",
            metric=weather_metric,
            forecast_error=sanitized_error("weather", exc),
        )
    return WeatherSnapshot(
        daily_summary=None,
        hourly_forecasts=None,
        weather_source="weatherproxy",
        metric=weather_metric,
        forecast=forecast,
    )


def build_output_renderers(profiles):
    return {
        name: build_renderer(profile.renderer)
        for name, profile in profiles.items()
    }


def render_outputs(
    snapshot,
    map_url,
    profiles,
    renderers,
    store=artifact_store,
):
    for name, profile in profiles.items():
        renderer = renderers[name]
        renderer.render(
            snapshot,
            map_url,
            store.output_path(profile.name, profile.filename),
            profile.width,
            profile.height,
            profile.options,
        )


def produce_artifacts(
    weather_svc,
    weather_metric,
    weather_publisher,
    map_url,
    profiles,
    renderers,
    store=artifact_store,
    status=None,
    success_state="ready",
    next_refresh_seconds=None,
):
    secrets = (getattr(weather_svc, "token", None),)
    cycle_started_at = utc_now()
    if status is not None:
        status.transition(
            "refreshing",
            cycle_started_at=cycle_started_at,
        )
    log.info("Retrieving forecast data")
    try:
        snapshot = build_weather_snapshot(
            weather_svc,
            weather_metric,
        )
    except Exception as exc:
        log.error(
            "An error occurred whilst getting weather data: %s",
            exception_text(exc, secrets),
        )
        if status is not None:
            status.transition(
                "degraded",
                failure_at=utc_now(),
                error=sanitized_error("weather", exc, secrets=secrets),
            )
        return False

    try:
        snapshot.show_forecast = weather_svc.num_hours > 0
        if isinstance(map_url, CalendarMap):
            map_url = map_url.resolve(weather_svc.metadata)
        log.info("Generating output profiles")
        render_outputs(
            snapshot,
            map_url,
            profiles,
            renderers,
            store,
        )
        store.write_snapshot(snapshot)
        store.write_ready(snapshot, profiles)
    except Exception as exc:
        log.error(
            "An error occurred whilst creating artifacts: %s",
            exception_text(exc, secrets),
        )
        if status is not None:
            status.transition(
                "degraded",
                failure_at=utc_now(),
                error=sanitized_error("render", exc, secrets=secrets),
            )
        return False

    publish_weather_snapshot(weather_publisher, snapshot)
    if status is not None:
        completed_at = utc_now()
        next_refresh_at = None
        if next_refresh_seconds is not None:
            next_refresh_at = completed_at + timedelta(
                seconds=next_refresh_seconds
            )
        if snapshot.forecast_error:
            status.transition(
                "degraded",
                failure_at=completed_at,
                error=snapshot.forecast_error,
                next_refresh_at=next_refresh_at,
                weather_generated_at=snapshot.generated_at,
            )
        else:
            status.transition(
                success_state,
                success_at=completed_at,
                next_refresh_at=next_refresh_at,
                weather_generated_at=snapshot.generated_at,
            )
    return True


def build_mqtt_weather_publisher(mqtt_config):
    if not mqtt_config.get("enabled", False):
        return None

    broker = mqtt_config.get("broker", "localhost")
    port = mqtt_config.get("port", 1883)
    base_topic = mqtt_config.get("base_topic", "inkplate/weather-calendar")
    retain = mqtt_config.get("retain", True)
    qos = mqtt_config.get("qos", 0)
    return MqttWeatherPublisher(
        broker=broker,
        port=port,
        base_topic=base_topic,
        retain=retain,
        qos=qos,
        client_id=mqtt_client_id("weather", mqtt_config.get("instance_id")),
    )


def publish_weather_snapshot(weather_publisher, snapshot):
    if weather_publisher is None:
        return {"success": True, "error": None}

    return weather_publisher.publish_snapshot(snapshot)


if __name__ == "__main__":
    sys.exit(main())

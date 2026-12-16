import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server
from artifacts import ArtifactStore
from output_profiles import load_output_profiles
from producer_config import ProducerConfig
from server_status import ServerStatus
from weather.weatherproxy.weatherproxy import WeatherProxyService
from web import create_app


class CalendarProxyTests(unittest.TestCase):
    def config(self):
        return {"weather": {"service": "weatherproxy", "url": "http://proxy:8090", "location": "landry"},
                "location": "Landry, FR", "google": {"apikey": "map", "staticmaps_mapid": "map-id"}}

    def test_proxy_config_needs_no_upstream_weather_key(self):
        settings = ProducerConfig.from_config(self.config())
        self.assertFalse(hasattr(settings, "weather_api_key"))
        adapter = WeatherProxyService(**settings.weather_proxy_config)
        self.assertEqual(adapter.location, "landry")
        self.assertEqual(adapter.url, "http://proxy:8090")

    def test_proxy_mode_rejects_double_overlay(self):
        config = self.config()
        config["current_conditions"] = {"source": "netatmo"}
        with self.assertRaisesRegex(ValueError, "second current-conditions overlay"):
            ProducerConfig.from_config(config)

    def payload(self):
        return {
            "schema_version": "2.1",
            "location": {"id": "landry", "timezone": "Europe/Paris"},
            "units": "metric", "source": "openweathermapv4",
            "forecast": {"available": True, "stale": True},
            "current": {
                "temperature": {"unit": "°C", "value": 8, "live": True, "min": 3, "max": 10},
                "icon": "icon/cloudy.png", "alerts": {"active": True},
                "humidity": 80, "wind": {"unit": "kmh", "value": 15},
            },
            "measurement_metadata": {
                "temperature": {"kind": "observation", "stale": False},
                "humidity": {"kind": "observation", "stale": False},
                "wind": {"kind": "observation", "stale": True},
                "icon": {"kind": "forecast", "stale": True},
            },
            "hourly": [],
        }

    @mock.patch("server.log")
    def test_degraded_render_publishes_fresh_readings_then_recovers(self, log):
        adapter = WeatherProxyService("http://proxy", "landry", num_hours=1, forecast_slice_hours=1)
        profiles, default = load_output_profiles({})
        publisher = mock.Mock()
        data = self.payload()
        with tempfile.TemporaryDirectory() as root, mock.patch.object(adapter, "_get", return_value=data):
            store = ArtifactStore(root)
            status = ServerStatus(store, mode="always_on", refresh_seconds=900,
                                  forecast_provider="weatherproxy", realtime_provider="weather",
                                  profiles=profiles)
            client = create_app(data_dir=root).test_client()
            def produce():
                return server.produce_artifacts(
                    adapter, True, publisher, "missing-map.png",
                    profiles, server.build_output_renderers(profiles), store,
                    status=status, next_refresh_seconds=900,
                )

            self.assertTrue(produce())
            stale = client.get("/api/v1/weather").json
            self.assertEqual(stale["current"], {
                "temperature": {"unit": "°C", "value": 8, "live": True}, "humidity": 80})
            self.assertEqual(stale["hourly"], [])
            self.assertFalse(stale["forecast"]["available"])
            self.assertEqual(publisher.publish_snapshot.call_args.args[0].to_payload(), stale)
            self.assertEqual(client.get("/api/v1/ready").status_code, 503)
            self.assertEqual(client.get(f"/api/v1/outputs/{default}/status").status_code, 200)
            producer = store.read_status()["producer"]
            self.assertEqual(producer["state"], "degraded")
            self.assertIsNone(producer["last_success_at"])
            self.assertIsNotNone(producer["next_refresh_at"])
            self.assertIn("stale", store.read_status()["error"]["message"])

            data["forecast"]["stale"] = False
            data["hourly"] = [{
                "dt": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)).isoformat(),
                "icon": "icon/cloudy.png", "temperature": {"unit": "°C", "value": 10},
                "rain_probability": 0,
            }]
            self.assertTrue(produce())
            restored = client.get("/api/v1/weather").json
            self.assertNotIn("forecast", restored)
            self.assertEqual(len(restored["hourly"]), 1)
            self.assertEqual(client.get("/api/v1/ready").status_code, 200)
            self.assertIsNone(store.read_status()["error"])

    @mock.patch("server.log")
    def test_no_readings_and_invalid_proxy_responses_are_distinct(self, log):
        data = self.payload()
        data["measurement_metadata"] = {}
        adapter = WeatherProxyService("http://proxy", "landry")
        with mock.patch.object(adapter, "_get", return_value=data):
            for available in (False, True):
                data["forecast"] = {"available": available, "stale": not available}
                snapshot = server.build_weather_snapshot(adapter, True)
                self.assertEqual(snapshot.daily_summary, {})
                self.assertIsNotNone(snapshot.forecast_error)
            data["forecast"]["stale"] = True
            for key, invalid in (("schema_version", "1.0"), ("location", {"id": "other"}),
                                 ("units", "imperial"), ("forecast", {})):
                with mock.patch.dict(data, {key: invalid}), self.assertRaises(ValueError):
                    server.build_weather_snapshot(adapter, True)

    def test_browser_forwarding_uses_private_token_and_conditional_headers(self):
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(os.environ, {
                "WEATHER_PROXY_URL": "http://proxy:8090", "WEATHER_PROXY_TOKEN": "private-token",
                "INKPLATE_VIEW_LOCATIONS": '["landry"]'}):
            app = create_app(data_dir=temporary)
            response = mock.Mock(status_code=200, headers={"ETag": '"revision"'})
            response.content = json.dumps({"locations": [{"id": "landry"}, {"id": "private"}]}).encode()
            with mock.patch("web.requests.get", return_value=response) as get:
                result = app.test_client().get("/api/v1/locations", headers={"If-None-Match": '"previous"'})
                self.assertEqual(result.json, {"locations": [{"id": "landry"}]})
                self.assertNotEqual(result.headers["ETag"], '"revision"')
                self.assertEqual(get.call_args.kwargs["headers"], {
                    "Authorization": "Bearer private-token"})
                self.assertNotIn("private-token", result.get_data(as_text=True))
                response.close.assert_called_once()
                client = app.test_client()
                self.assertEqual(client.get("/api/v1/locations/private/weather").status_code, 404)
                get.assert_called_once()
                self.assertEqual(client.get("/api/v1/locations", headers={
                    "If-None-Match": result.headers["ETag"]}).status_code, 304)
                data = self.payload()
                data["observations"] = [{"device_id": "private"}]
                data["measurement_metadata"]["temperature"]["module_id"] = "private"
                response.content = json.dumps(data).encode()
                public = client.get("/api/v1/locations/landry/weather")
                self.assertNotIn(b"private", public.data)
                self.assertEqual(public.json["current"]["temperature"]["value"], 8)



if __name__ == "__main__":
    unittest.main()

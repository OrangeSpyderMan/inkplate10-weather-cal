"""Upgrade contract with temporary operator files, simulated services and real activation."""
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bin"), str(ROOT / "server")]
import calendar_setup
import install_server
from weather_proxy.config import read_environment


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.work = self.root / ".weathercal-migration"
        self.source = self.root / "server/config/config.yaml"
        self.source.parent.mkdir(parents=True)
        self.env = self.root / ".env"
        self.env.write_text("WEATHER_API_KEY=private-key\nGOOGLE_API_KEY=map\nNETATMO_REFRESH_TOKEN=seed\n")
        self.calendar = {
            "location": "My place", "weather": {"service": "openweathermapv4",
                "apikey": "${WEATHER_API_KEY}", "num_hourly_forecasts": 1, "forecastslicehours": 1},
            "outputs": {"default": "landscape"}, "server": {"refreshminutes": 10},
        }
        self.source.write_text(yaml.safe_dump(self.calendar))
        self.args = dict(root=self.root, native=False, work=self.work, source=self.source, env=self.env,
                         proxy_url="http://weather-proxy:8090", compose=["docker", "compose"],
                         managed=["docker", "compose", "-f", "docker-compose.yml",
                                  "-f", ".weathercal-migration/compose.json"],
                         mode="docker", station=False, options=dict(latitude=45, longitude=6,
                         timezone_name="Europe/Paris", location_id="home"))
        self.payload = {
            "schema_version": "2.1", "location": {"id": "home", "timezone": "Europe/Paris"},
            "forecast": {"available": True, "stale": False}, "units": "metric",
            "current": {"temperature": {"unit": "C", "value": 20}, "icon": "icon/sun.png"},
            "hourly": [{"temperature": {"unit": "C", "value": 20}, "icon": "icon/sun.png",
                        "rain_probability": 0, "dt": (dt.datetime.now(dt.timezone.utc)
                                                       + dt.timedelta(hours=3)).isoformat()}]}
        run = mock.patch("calendar_setup.subprocess.run")
        self.run = run.start()
        self.addCleanup(run.stop)
        get = mock.patch("weather_proxy.migrate.requests.get")
        self.get = get.start()
        self.addCleanup(get.stop)
        self.get.return_value.status_code = 200
        self.get.return_value.json.return_value = self.payload

    def test_compose_failure_and_resume_preserves_original(self):
        before = self.source.read_bytes(), self.env.read_bytes()
        self.payload["location"]["id"] = "other"
        with self.assertRaisesRegex(ValueError, "different location"):
            calendar_setup.provision(**self.args)
        self.assertEqual(before, (self.source.read_bytes(), self.env.read_bytes()))
        self.assertTrue((self.work / "compose.json").exists())
        self.run.reset_mock()
        self.payload["location"]["id"] = "home"
        token = calendar_setup.provision(**self.args)
        self.assertTrue(token)
        self.assertFalse(any("stop" in call.args[0] for call in self.run.call_args_list))
        self.assertEqual(self.source.with_name("config.yaml.direct-provider.bak").read_bytes(), before[0])
        self.assertEqual(self.env.with_name(".env.direct-provider.bak").read_bytes(), before[1])
        self.assertNotIn("private-key", self.env.read_text())
        self.assertNotIn("NETATMO_", self.env.read_text())
        self.assertEqual(read_environment(self.env)["WEATHER_PROXY_TOKEN"], token)
        result = yaml.safe_load(self.source.read_text())
        self.assertEqual(result["outputs"], self.calendar["outputs"])
        self.assertEqual(result["weather"]["url"], self.args["proxy_url"])
        self.assertNotIn(token, self.source.read_text())
        admin = read_environment(self.work / "proxy/weather.env")["WEATHER_PROXY_TOKEN"]
        self.assertNotEqual(token, admin)
        self.assertNotIn(admin, self.env.read_text())
        self.assertEqual(self.get.call_args_list[-2].kwargs["headers"]["Authorization"], "Bearer " + admin)

        self.assertEqual(self.get.call_args.kwargs["headers"]["Authorization"], "Bearer " + token)

    def test_resume_between_config_and_environment_checks_both_files(self):
        before = self.env.read_bytes()
        with mock.patch.object(calendar_setup, "finish_cutover", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                calendar_setup.provision(**self.args)
        self.assertEqual(self.env.read_bytes(), before)
        config = install_server.read_simple_yaml(self.source)
        self.assertFalse(install_server.is_direct(config))
        self.env.write_text("OPERATOR_EDIT=yes")
        with self.assertRaises(SystemExit):
            install_server.resume_cutover(self.work, self.source, self.env, config, False)
        self.assertEqual(self.env.read_text(), "OPERATOR_EDIT=yes")
        self.env.write_bytes(before)
        install_server.resume_cutover(self.work, self.source, self.env, config, False)
        self.assertEqual(self.env.with_name(".env.direct-provider.bak").read_bytes(), before)
        self.assertEqual(read_environment(self.env)["WEATHER_PROXY_TOKEN"],
                         read_environment(self.work / "plan/weather.env")["WEATHER_PROXY_CALENDAR_TOKEN"])
        self.assertFalse((self.work / "pending.json").exists())

    def test_flow_mapping_is_detected(self):
        config = install_server.parse_simple_yaml("weather: {service: accuweather}")
        self.assertTrue(install_server.is_direct(config))

    def test_native_migration_reads_rotation_after_stop(self):
        self.calendar["current_conditions"] = {"source": "netatmo", "netatmo": {
            "client_id": "id", "client_secret": "secret", "device_id": "main",
            "refresh_token": "${NETATMO_REFRESH_TOKEN}"}}
        self.source.write_text(yaml.safe_dump(self.calendar))
        self.args.update(station=True, native=True, mode="systemd", proxy_url="http://127.0.0.1:8090")
        self.args["options"]["netatmo_user_id"] = "owner"
        self.payload["observations"] = [{"device_id": "main", "module_id": "main",
                                         "measurements": {"temperature": {"stale": False}}}]
        def rotate(command, **kwargs):
            if "stop" in command:
                path = self.root / "server/data/netatmo-token.json"
                path.parent.mkdir()
                path.write_text('{"refresh_token":"rotated"}')
        self.run.side_effect = rotate
        with mock.patch.object(calendar_setup, "NATIVE_PROXY", self.root / "proxy"):
            calendar_setup.provision(**self.args)
        plan = self.work / "plan"
        self.assertEqual(read_environment(plan / "weather.env")["NETATMO_REFRESH_TOKEN"], "rotated")
        self.assertEqual(yaml.safe_load((plan / "weather-proxy.yaml").read_text())["server"]["host"], "127.0.0.1")
        self.assertNotIn("rotated", self.source.read_text() + self.env.read_text())

    def test_fresh_standalone_keeps_provider_out_of_calendar(self):
        answers = json.loads((ROOT / "bin/install_server.answers.example.json").read_text())
        self.args.update(settings=install_server.render_settings(answers, "docker"), answers=answers)
        token = calendar_setup.provision(**self.args)
        self.assertTrue(token)
        self.get.assert_not_called()
        self.assertNotIn("WEATHER_API_KEY", install_server.render_env(answers, False))
        self.assertNotIn("NETATMO", install_server.render_config(answers, "docker"))
        self.assertEqual(read_environment(self.work / "proxy/weather.env")["WEATHER_API_KEY"],
                         answers["weather_api_key"])

    def test_unknown_provider_fails_before_stop(self):
        self.calendar["weather"]["service"] = "not-a-provider"
        self.source.write_text(yaml.safe_dump(self.calendar))
        with self.assertRaisesRegex(ValueError, "Migration requires"):
            calendar_setup.provision(**self.args)
        self.run.assert_not_called()

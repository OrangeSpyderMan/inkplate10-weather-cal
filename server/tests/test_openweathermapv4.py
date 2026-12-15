import json
import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import requests


SERVER_DIR = pathlib.Path(__file__).resolve().parents[1]
FIXTURE_DIR = (
    pathlib.Path(__file__).resolve().parent
    / "fixtures"
    / "openweathermapv4"
)
sys.path.insert(0, str(SERVER_DIR))

from weather.http import RateLimited, request_budget
from weather.openweathermapv4.openweathermapv4 import OpenWeatherMapv4Service


def fixture(name):
    with (FIXTURE_DIR / name).open(encoding="utf-8") as fixture_file:
        return json.load(fixture_file)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.closed = False

    def json(self):
        return self.payload

    def close(self):
        self.closed = True


class OpenWeatherMapv4ServiceTests(unittest.TestCase):
    def setUp(self):
        self.responses = []
        self.get_patcher = mock.patch(
            "weather.openweathermapv4.openweathermapv4.requests.get",
            side_effect=self.request,
        )
        self.get = self.get_patcher.start()
        self.service = OpenWeatherMapv4Service(
            "weather-key",
            "Landry,FR",
            num_hours=6,
            metric=True,
        )

    def tearDown(self):
        self.get_patcher.stop()

    def request(self, url, params=None, timeout=None, allow_redirects=False):
        if url.endswith("/geo/1.0/direct"):
            payload = fixture("geocode.json")
        elif url.endswith("/data/4.0/onecall/current"):
            payload = fixture("current.json")
        elif url.endswith("/data/4.0/onecall/timeline/1day"):
            payload = fixture("daily.json")
        elif url.endswith("/data/4.0/onecall/timeline/1h"):
            payload = fixture("hourly-page-1.json")
        elif url.endswith("timeline/1h?page=2&units=metric"):
            payload = fixture("hourly-page-2.json")
        else:
            raise AssertionError(f"unexpected URL {url}")

        response = FakeResponse(payload)
        self.responses.append(response)
        return response

    def freeze_provider_time(self, now):
        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return now.replace(tzinfo=None)
                return now.astimezone(tz)

        return mock.patch(
            "weather.openweathermapv4.openweathermapv4.datetime",
            FixedDateTime,
        )

    def test_resolves_location_with_geocoding_api(self):
        self.assertEqual((self.service.lat, self.service.lon), (45.572, 6.739))
        self.get.assert_called_once_with(
            "https://api.openweathermap.org/geo/1.0/direct",
            params={
                "q": "Landry,FR",
                "limit": 1,
                "appid": "weather-key",
            },
            timeout=20,
            allow_redirects=False,
        )

    def test_builds_daily_summary_from_current_and_daily_endpoints(self):
        summary = self.service.get_daily_summary()

        self.assertEqual(
            summary,
            {
                "icon": "icon/day/partly-clear.png",
                "alerts": {
                    "active": True,
                    "ids": ["8B46C632-DCA7-44D7-8BDF-02445621BAFF"],
                },
                "temperature": {
                    "unit": "\N{DEGREE SIGN}C",
                    "value": 16,
                    "min": 10,
                    "max": 24,
                },
                "wind": {
                    "unit": "m/s",
                    "value": 2.3,
                    "gust": 4.1,
                    "direction": 225,
                },
                "rain": {
                    "unit": "mm",
                    "value": 0.7,
                    "last_hour": 0.7,
                    "rate_unit": "mm/h",
                    "rate_basis": "last_hour_average",
                },
            },
        )

    def test_daily_timeout_preserves_current_and_paginated_hourly_data(self):
        def request(url, **kwargs):
            if url.endswith("/timeline/1day"):
                raise requests.ReadTimeout("private-key")
            return self.request(url, **kwargs)

        self.get.side_effect = request
        now = datetime(2026, 6, 9, 7, 20, tzinfo=timezone.utc)
        with (
            self.freeze_provider_time(now),
            request_budget(lambda: None) as attempts,
            self.assertLogs("weather.openweathermapv4.openweathermapv4", "WARNING") as logs,
        ):
            forecast = self.service.fetch()
        self.assertNotIn("private-key", str(logs.output))
        self.assertEqual(forecast.current.temperature.to_dict(), {"unit": "°C", "value": 16})
        self.assertEqual(len(forecast.hourly), 6)
        self.assertEqual([item.get("status_code") for item in attempts], [200, None, 200, 200])
        self.assertEqual(attempts[1]["error"], "ReadTimeout")
        self.get.side_effect = self.request
        self.assertEqual(self.service.get_daily_summary()["temperature"]["max"], 24)

    def test_daily_rate_limit_and_authentication_failures_stop_fetch(self):
        for code, exception in [(429, RateLimited), (401, ValueError)]:
            with self.subTest(code=code):
                self.get.reset_mock()
                failure = FakeResponse({}, code)
                failure.headers = {}
                self.get.side_effect = [FakeResponse(fixture("current.json")), failure]
                with self.assertRaises(exception):
                    self.service.fetch()
                self.assertEqual(self.get.call_count, 2)
                self.assertTrue(failure.closed)

    def test_current_and_hourly_timeouts_still_fail_the_fetch(self):
        for suffix in ("/current", "/timeline/1h"):
            def request(url, **kwargs):
                if url.endswith(suffix):
                    raise requests.ReadTimeout()
                return self.request(url, **kwargs)
            self.get.side_effect = request
            with self.subTest(suffix=suffix), self.assertRaises(requests.ReadTimeout):
                self.service.fetch()

    def test_fetch_returns_complete_typed_forecast(self):
        location_timezone = timezone(timedelta(hours=2))
        now = datetime(2026, 6, 9, 9, 20, tzinfo=location_timezone)

        with self.freeze_provider_time(now):
            forecast = self.service.fetch()

        self.assertEqual(forecast.current.temperature.value, 16)
        self.assertEqual(len(forecast.hourly), 6)
        self.assertEqual(forecast.hourly[0].wind.unit, "m/s")

    def test_follows_hourly_pagination_for_all_six_forecast_slots(self):
        location_timezone = timezone(timedelta(hours=2))
        now = datetime(2026, 6, 9, 9, 20, tzinfo=location_timezone)

        with self.freeze_provider_time(now):
            forecasts = self.service.get_hourly_forecast()

        self.assertEqual(len(forecasts), 6)
        self.assertEqual(
            [forecast["temperature"]["value"] for forecast in forecasts],
            [12, 15, 18, 21, 24, 27],
        )
        self.assertEqual(
            [forecast["rain_probability"] for forecast in forecasts],
            [2, 5, 8, 11, 14, 17],
        )
        self.assertTrue(
            all(forecast["wind"]["unit"] == "m/s" for forecast in forecasts)
        )
        self.assertTrue(
            all("value" in forecast["wind"] for forecast in forecasts)
        )
        self.assertEqual(
            [forecast["dt"].strftime("%-I%p").lower() for forecast in forecasts],
            ["12pm", "3pm", "6pm", "9pm", "12am", "3am"],
        )
        self.assertTrue(
            all(
                forecast["dt"].utcoffset().total_seconds() == 7200
                for forecast in forecasts
            )
        )
        second_page_call = self.get.call_args_list[-1]
        self.assertEqual(
            second_page_call,
            mock.call(
                "https://api.openweathermap.org/data/4.0/onecall/"
                "timeline/1h?page=2&units=metric",
                params=None,
                timeout=20,
                allow_redirects=False,
            ),
        )

    def test_hourly_forecast_skips_current_local_boundary(self):
        location_timezone = timezone(timedelta(hours=2))
        start = datetime(2026, 6, 10, 9, tzinfo=location_timezone)
        now = start + timedelta(minutes=20)

        def entry(hour_offset, temperature):
            return {
                "dt": int((start + timedelta(hours=hour_offset)).timestamp()),
                "temp": temperature,
                "humidity": 50,
                "wind_speed": 1,
                "pop": 0,
                "weather": [{"icon": "01d"}],
            }

        page = {
            "timezone_offset": 7200,
            "data": [entry(offset, 15 + offset) for offset in range(21)],
        }

        def request(url, params=None, timeout=None, allow_redirects=False):
            if url.endswith("/data/4.0/onecall/timeline/1h"):
                return FakeResponse(page)
            raise AssertionError(f"unexpected URL {url}")

        self.get.side_effect = request

        with self.freeze_provider_time(now):
            forecasts = self.service.get_hourly_forecast()

        self.assertEqual(
            [forecast["dt"].strftime("%-I%p").lower() for forecast in forecasts],
            ["12pm", "3pm", "6pm", "9pm", "12am", "3am"],
        )
        self.assertEqual(
            [forecast["temperature"]["value"] for forecast in forecasts],
            [18, 21, 24, 27, 30, 33],
        )

    def test_hourly_forecast_uses_lead_time_before_slice_boundary(self):
        location_timezone = timezone(timedelta(hours=2))
        start = datetime(2026, 6, 16, 15, tzinfo=location_timezone)
        now = datetime(2026, 6, 16, 17, 59, tzinfo=location_timezone)

        def entry(hour_offset, temperature):
            return {
                "dt": int((start + timedelta(hours=hour_offset)).timestamp()),
                "temp": temperature,
                "humidity": 50,
                "wind_speed": 1,
                "pop": 0,
                "weather": [{"icon": "01d"}],
            }

        page = {
            "timezone_offset": 7200,
            "data": [entry(offset, 15 + offset) for offset in range(24)],
        }

        def request(url, params=None, timeout=None, allow_redirects=False):
            if url.endswith("/data/4.0/onecall/timeline/1h"):
                return FakeResponse(page)
            raise AssertionError(f"unexpected URL {url}")

        self.get.side_effect = request

        with self.freeze_provider_time(now):
            forecasts = self.service.get_hourly_forecast()

        self.assertEqual(
            [forecast["dt"].strftime("%-I%p").lower() for forecast in forecasts],
            ["9pm", "12am", "3am", "6am", "9am", "12pm"],
        )

    def test_hourly_forecast_uses_configured_slice_hours(self):
        location_timezone = timezone(timedelta(hours=2))
        start = datetime(2026, 6, 10, 9, tzinfo=location_timezone)
        now = start + timedelta(minutes=20)
        service = OpenWeatherMapv4Service(
            "weather-key",
            "Landry,FR",
            num_hours=6,
            forecast_slice_hours=2,
            forecast_lead_minutes=0,
        )

        def entry(hour_offset, temperature):
            return {
                "dt": int((start + timedelta(hours=hour_offset)).timestamp()),
                "temp": temperature,
                "humidity": 50,
                "wind_speed": 1,
                "pop": 0,
                "weather": [{"icon": "01d"}],
            }

        page = {
            "timezone_offset": 7200,
            "data": [entry(offset, 15 + offset) for offset in range(16)],
        }

        def request(url, params=None, timeout=None, allow_redirects=False):
            if url.endswith("/data/4.0/onecall/timeline/1h"):
                return FakeResponse(page)
            raise AssertionError(f"unexpected URL {url}")

        self.get.side_effect = request

        with self.freeze_provider_time(now):
            forecasts = service.get_hourly_forecast()

        self.assertEqual(
            [forecast["dt"].strftime("%-I%p").lower() for forecast in forecasts],
            ["10am", "12pm", "2pm", "4pm", "6pm", "8pm"],
        )

    def test_hourly_forecast_supports_slice_hours_across_midnight(self):
        location_timezone = timezone(timedelta(hours=2))
        start = datetime(2026, 6, 16, tzinfo=location_timezone)
        now = start
        service = OpenWeatherMapv4Service(
            "weather-key",
            "Landry,FR",
            num_hours=6,
            forecast_slice_hours=7,
            forecast_lead_minutes=0,
        )

        def entry(hour_offset, temperature):
            return {
                "dt": int((start + timedelta(hours=hour_offset)).timestamp()),
                "temp": temperature,
                "humidity": 50,
                "wind_speed": 1,
                "pop": 0,
                "weather": [{"icon": "01d"}],
            }

        page = {
            "timezone_offset": 7200,
            "data": [entry(offset, 15 + offset) for offset in range(48)],
        }

        def request(url, params=None, timeout=None, allow_redirects=False):
            if url.endswith("/data/4.0/onecall/timeline/1h"):
                return FakeResponse(page)
            raise AssertionError(f"unexpected URL {url}")

        self.get.side_effect = request

        with self.freeze_provider_time(now):
            forecasts = service.get_hourly_forecast()

        self.assertEqual(
            [forecast["dt"].strftime("%-I%p").lower() for forecast in forecasts],
            ["1am", "8am", "3pm", "10pm", "5am", "12pm"],
        )

    def test_preserves_units_when_midnight_is_on_the_next_page(self):
        location_timezone = timezone(timedelta(hours=2))
        start = datetime(2026, 6, 10, 9, tzinfo=location_timezone)

        def entry(hour_offset, temperature):
            return {
                "dt": int((start + timedelta(hours=hour_offset)).timestamp()),
                "temp": temperature,
                "humidity": 50,
                "wind_speed": 1,
                "pop": 0,
                "weather": [{"icon": "01d"}],
            }

        first_page = {
            "timezone_offset": 7200,
            "data": [entry(offset, 15 + offset) for offset in range(15)],
            "next": (
                "http://api.openweathermap.org/data/4.0/onecall/"
                "timeline/1h?start=1781042400&appid=weather-key"
            ),
        }
        second_page = {
            "timezone_offset": 7200,
            "data": [entry(offset, 12 + offset - 15) for offset in range(15, 22)],
        }

        def request(url, params=None, timeout=None, allow_redirects=False):
            if url.endswith("/data/4.0/onecall/timeline/1h"):
                return FakeResponse(first_page)
            if url == (
                "https://api.openweathermap.org/data/4.0/onecall/"
                "timeline/1h?start=1781042400&appid=weather-key&units=metric"
            ):
                return FakeResponse(second_page)
            raise AssertionError(f"unexpected URL {url}")

        self.get.side_effect = request

        now = start - timedelta(minutes=1)

        with self.freeze_provider_time(now):
            forecasts = self.service.get_hourly_forecast()

        self.assertEqual(
            [forecast["dt"].strftime("%-I%p").lower() for forecast in forecasts],
            ["12pm", "3pm", "6pm", "9pm", "12am", "3am"],
        )
        self.assertEqual(
            [forecast["temperature"]["value"] for forecast in forecasts],
            [18, 21, 24, 27, 12, 15],
        )

    def test_rejects_unexpected_pagination_before_sending_another_request(self):
        for url in (
            "https://other.example/data/4.0/onecall/timeline/1h",
            "https://api.openweathermap.org/unexpected",
            "https://user@api.openweathermap.org/data/4.0/onecall/timeline/1h",
        ):
            with self.subTest(url=url):
                self.get.reset_mock()
                self.get.side_effect = [FakeResponse({"data": [], "next": url + "?appid=secret"})]
                with self.assertRaisesRegex(ValueError, "pagination destination") as error:
                    self.service.get_hourly_forecast()
                self.assertNotIn("secret", str(error.exception))
                self.get.assert_called_once()

    def test_normalizes_kelvin_temperature_from_malformed_page(self):
        self.assertEqual(self.service._temperature_value(285.15), 12)

    def test_closes_all_http_responses(self):
        self.service.get_daily_summary()
        location_timezone = timezone(timedelta(hours=2))
        now = datetime(2026, 6, 9, 9, 20, tzinfo=location_timezone)

        with self.freeze_provider_time(now):
            self.service.get_hourly_forecast()

        self.assertTrue(all(response.closed for response in self.responses))

from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import requests as http
from ..models import ForecastData
from ..selection import even_select
from ..service import ForecastUnavailable, ProviderConfigurationError


DISPLAY_FIELDS = frozenset(("temperature", "humidity", "wind", "rain", "icon", "alerts"))


def fresh_observations(data):
    """Keep only measurements the proxy explicitly marks as fresh observations."""
    current = {}
    for field, metadata in data.get("measurement_metadata", {}).items():
        if metadata.get("kind") != "observation" or metadata.get("stale") is not False:
            continue
        if field in DISPLAY_FIELDS and field in data["current"]:
            current[field] = data["current"][field]
    if "temperature" in current:
        # The proxy overlays station temperature on forecast daily extremes.
        current["temperature"] = {k: v for k, v in current["temperature"].items()
                                  if k not in ("min", "max")}
    return current


class WeatherProxyService:
    def __init__(self, url, location, metric=True, num_hours=6,
                 forecast_slice_hours=3, forecast_lead_minutes=15, token=None):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ProviderConfigurationError("weather.url must be an HTTP(S) WeatherProxy URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ProviderConfigurationError("weather.url must not contain credentials, a query, or a fragment")
        if not location:
            raise ProviderConfigurationError("weather.location must name a proxy location")
        self.url, self.location = url.rstrip("/"), location
        self.metric, self.num_hours = metric, num_hours
        self.forecast_slice_hours, self.forecast_lead_minutes = forecast_slice_hours, forecast_lead_minutes
        self.token = token
        self.metadata = None

    def _get(self, path):
        response = http.get(f"{self.url}/api/v1/{path}",
                            headers={"Authorization": f"Bearer {self.token}"} if self.token else {},
                            params={"units": "metric" if self.metric else "imperial"}, timeout=20, allow_redirects=False)
        try:
            if response.status_code != 200:
                raise ValueError(f"WeatherProxy returned {response.status_code}")
            return response.json()
        finally:
            response.close()

    def location_metadata(self):
        if self.metadata is None:
            self.metadata = next((item for item in self._get("locations")["locations"]
                                  if item["id"] == self.location), None)
            if self.metadata is None:
                raise ValueError("Configured WeatherProxy location does not exist")
        return self.metadata

    def fetch(self):
        data = self._get(f"locations/{quote(self.location, safe='')}/weather")
        return self.forecast_from_payload(data)

    def forecast_from_payload(self, data):
        """Validate and select slots from a cached proxy response."""
        if data.get("schema_version") != "2.1" or not isinstance(data.get("forecast"), dict):
            raise ValueError("WeatherProxy has no compatible forecast")
        if data["location"]["id"] != self.location:
            raise ValueError("WeatherProxy returned a different location")
        if data.get("units") != ("metric" if self.metric else "imperial"):
            raise ValueError("WeatherProxy returned unexpected units")
        self.metadata = data["location"]
        forecast = data["forecast"]
        if not isinstance(forecast.get("available"), bool) or not isinstance(forecast.get("stale"), bool):
            raise ValueError("Invalid WeatherProxy forecast status")
        if not forecast["available"]:
            raise ForecastUnavailable("WeatherProxy forecast is unavailable", fresh_observations(data))
        if forecast["stale"]:
            raise ForecastUnavailable("WeatherProxy forecast is stale", fresh_observations(data))
        cutoff = datetime.now(timezone.utc) + timedelta(minutes=self.forecast_lead_minutes)
        even = forecast.get("sampling") == "even"
        hourly = []
        for value in data["hourly"]:
            entry = dict(value)
            entry["dt"] = datetime.fromisoformat(entry["dt"])
            local = entry["dt"].astimezone(ZoneInfo(self.metadata["timezone"]))
            slot = local.toordinal() * 24 + local.hour
            if entry["dt"] > cutoff and (even or slot % self.forecast_slice_hours == 0):
                hourly.append(entry)
        if len(hourly) < self.num_hours:
            raise ForecastUnavailable("WeatherProxy has insufficient future forecast slots",
                                      fresh_observations(data))
        hourly = even_select(self.num_hours, hourly) if even else hourly[:self.num_hours]
        # Older proxies could mark an overlay stale without removing its value.
        metadata = data.get("measurement_metadata", {})
        current = {key: value for key, value in data["current"].items()
                   if key in DISPLAY_FIELDS and not (metadata.get(key, {}).get("kind") == "observation"
                           and metadata[key].get("stale"))}
        if "temperature" not in current and "temperature" in data["current"]:
            raise ForecastUnavailable("WeatherProxy station expired", fresh_observations(data))
        return ForecastData.from_dicts(current, hourly).validate()


def build_provider(config):
    return WeatherProxyService(
        url=config.get("url", ""), location=config["location"], metric=config.get("metric", True),
        num_hours=config.get("num_hours", 6), forecast_slice_hours=config.get("forecast_slice_hours", 3),
        forecast_lead_minutes=config.get("forecast_lead_minutes", 15), token=config.get("token"),
    )

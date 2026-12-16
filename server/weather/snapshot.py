import copy
import datetime as dt

from .models import ForecastData


SCHEMA_VERSION = "2.0"


class WeatherSnapshot:
    def __init__(
        self,
        daily_summary,
        hourly_forecasts,
        weather_source,
        metric=True,
        generated_at=None,
        forecast=None,
        forecast_error=None,
    ):
        self.forecast = forecast or ForecastData.from_dicts(
            daily_summary,
            hourly_forecasts,
        )
        self.show_forecast = True
        self.forecast_error = forecast_error
        self.weather_source = weather_source
        self.metric = metric
        self.generated_at = generated_at or dt.datetime.now(dt.timezone.utc)

    def to_payload(self):
        payload = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": self.generated_at.isoformat(),
            "source": self.weather_source,
            "units": "metric" if self.metric else "imperial",
            "current": _serializable(self.daily_summary),
            "hourly": _serializable(self.hourly_forecasts),
        }
        if self.forecast_error:
            payload["forecast"] = {"available": False, "reason": self.forecast_error["message"]}
        return payload

    @property
    def daily_summary(self):
        return self.forecast.current_dict()

    @property
    def hourly_forecasts(self):
        return self.forecast.hourly_dicts()


def _serializable(value):
    if isinstance(value, dt.datetime):
        return value.isoformat()

    if isinstance(value, dict):
        return {key: _serializable(item) for key, item in value.items()}

    if isinstance(value, list):
        return [_serializable(item) for item in value]

    return copy.deepcopy(value)

"""Provider HTTP boundary; direct callers need no proxy or storage dependencies."""

from contextlib import contextmanager
from contextvars import ContextVar
import math
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests


_budget = ContextVar("weather_request_budget", default=None)


# Only fixed route names may enter diagnostics. Pagination URLs and dynamic
# path components can contain credentials or identify a station/location.
_ENDPOINTS = {
    "/geo/1.0/direct", "/data/3.0/onecall", "/data/4.0/onecall/current",
    "/data/4.0/onecall/timeline/1day", "/data/4.0/onecall/timeline/1h",
    "/locations/v1/search", "/locations/v1/cities/geoposition/search",
    "/api/getstationsdata", "/oauth2/token", "/webhooks/v1/",
}


def _endpoint(url):
    path = urlsplit(url).path
    if path in _ENDPOINTS:
        return path
    for prefix in ("/forecasts/v1/daily/1day/", "/forecasts/v1/hourly/12hour/",
                   "/currentconditions/v1/"):
        if path.startswith(prefix):
            return prefix + "{location}"
    return "unknown"


class RateLimited(ValueError):
    def __init__(self, retry_after=60):
        super().__init__("Upstream weather request rate limited")
        self.retry_after = retry_after


@contextmanager
def request_budget(guard, seconds=None):
    attempts = []
    deadline = None if seconds is None else time.monotonic() + seconds
    token = _budget.set((guard, attempts, deadline))
    try:
        yield attempts
    finally:
        _budget.reset(token)


def request(method, *args, **kwargs):
    budget = _budget.get()
    if budget is None:
        response = getattr(requests, method)(*args, **kwargs)
    else:
        guard, attempts, deadline = budget
        started = time.monotonic()
        if deadline is not None:
            remaining = deadline - started
            if remaining <= 0:
                raise requests.Timeout("Provider job deadline exceeded")
            kwargs["timeout"] = min(remaining, kwargs.get("timeout", remaining))
        guard()
        attempt = {"endpoint": _endpoint(args[0] if args else kwargs["url"])}
        attempts.append(attempt)
        try:
            response = getattr(requests, method)(*args, **kwargs)
            attempt["status_code"] = response.status_code
        except requests.RequestException as exc:
            attempt["error"] = type(exc).__name__
            raise
        finally:
            attempt["duration_ms"] = round((time.monotonic() - started) * 1000)
    if response.status_code == 429:
        retry = response.headers.get("Retry-After", "60")
        try:
            seconds = max(1, float(retry))
        except (ValueError, TypeError):
            try:
                seconds = max(1, (parsedate_to_datetime(retry) - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError):
                seconds = 60
        response.close()
        if not math.isfinite(seconds):
            seconds = 60
        raise RateLimited(seconds)
    return response


def get(*args, **kwargs):
    return request("get", *args, **kwargs)


def post(*args, **kwargs):
    return request("post", *args, **kwargs)

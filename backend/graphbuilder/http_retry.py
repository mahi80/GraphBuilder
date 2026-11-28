"""One retry policy for outbound HTTP (Azure AI Search, Cohere on Foundry, other REST APIs).

Retries connection errors, timeouts, 408, 429 and 5xx with exponential backoff, honouring `Retry-After` /
`retry-after-ms`; never sleeps after the last attempt. Other 4xx are returned at once (they won't get better).
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

log = logging.getLogger(__name__)
RETRY_STATUS = {408, 429, 500, 502, 503, 504}


def retry_after(r: httpx.Response | None) -> float | None:
    if r is None:
        return None
    ms = r.headers.get("retry-after-ms")
    if ms:
        try:
            return float(ms) / 1000
        except ValueError:
            pass
    ra = r.headers.get("retry-after")
    if ra:
        try:
            return float(ra)
        except ValueError:
            return None
    return None


def request(send: Callable[[], httpx.Response], *, attempts: int = 5, max_wait: float = 30.0,
            what: str = "request", sleep: Callable[[float], None] | None = None) -> httpx.Response:
    """Call `send()` until it returns a non-retryable response or attempts run out. Transport errors on the last
    attempt are raised; a retryable status on the last attempt is returned for the caller to raise."""
    sleep = sleep or time.sleep                      # looked up per call, so tests can patch time.sleep
    for i in range(attempts):
        last = i == attempts - 1
        try:
            r = send()
        except (httpx.TransportError, httpx.TimeoutException) as e:
            if last:
                raise
            wait = min(2 ** i + random.random(), max_wait)
            log.warning("%s: %s, retrying in %.1fs (%d/%d)", what, type(e).__name__, wait, i + 1, attempts)
            sleep(wait)
            continue
        if r.status_code not in RETRY_STATUS or last:
            return r
        wait = min(retry_after(r) or (2 ** i + random.random()), max_wait)
        log.warning("%s: HTTP %s, retrying in %.1fs (%d/%d)", what, r.status_code, wait, i + 1, attempts)
        sleep(wait)
    raise AssertionError("unreachable")


def post(client: httpx.Client, url: str, *, attempts: int = 5, what: str = "", **kw: Any) -> httpx.Response:
    return request(lambda: client.post(url, **kw), attempts=attempts, what=what or url.split("?")[0])


_SHARED: dict[float, httpx.Client] = {}
_LOCK = threading.Lock()


def shared_client(timeout: float = 60) -> httpx.Client:
    """One pooled client per timeout for calls that don't pass their own (no new connection pool per request)."""
    with _LOCK:
        c = _SHARED.get(timeout)
        if c is None or c.is_closed:
            c = _SHARED[timeout] = httpx.Client(timeout=timeout)
        return c

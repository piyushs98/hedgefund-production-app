"""Order-status reads. At most one HTTP every 10 seconds per order.

HTTP 429 waits 15 seconds and is retried once. A 429 is never a status.
"""

from __future__ import annotations

import time

POLL_S = 10.0
BACKOFF_S = 15.0


class RateLimited(Exception):
    """The status read was rate limited. It is not an order status."""

    def __init__(self, message: str = "HTTP 429"):
        super().__init__(message)
        self.status = 429


def is_rate_limited_text(text: str) -> bool:
    body = str(text or "")
    return "TOO_MANY_REQUESTS" in body or "HTTP Status: 429" in body


def is_rate_limited(exc: BaseException) -> bool:
    status = getattr(exc, "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    try:
        if int(status) == 429:
            return True
    except (TypeError, ValueError):
        pass
    return is_rate_limited_text(str(exc))


class StatusPoll:
    """One real status per order per 10 seconds. The cache is never a 429."""

    def __init__(self, sleep=None, monotonic=None):
        self._sleep = sleep or time.sleep
        self._monotonic = monotonic or time.monotonic
        self._at: dict[str, float] = {}
        self._cache: dict[str, dict] = {}

    def read(self, client_order_id: str, fetch, *, fresh: bool = False) -> dict:
        now = self._monotonic()
        last = self._at.get(client_order_id)
        if last is not None and now - last < POLL_S:
            if not fresh:
                cached = self._cache.get(client_order_id)
                if cached is not None:
                    return dict(cached)
                raise RateLimited("order status not due")
            self._sleep(POLL_S - (now - last))
        return self._fetch(client_order_id, fetch)

    def _fetch(self, client_order_id: str, fetch) -> dict:
        try:
            parsed = fetch()
        except Exception as exc:
            if not is_rate_limited(exc):
                raise
            self._sleep(BACKOFF_S)
            try:
                parsed = fetch()
            except Exception as again:
                if is_rate_limited(again):
                    self._at[client_order_id] = self._monotonic()
                    raise RateLimited(str(again)) from None
                raise
        if not isinstance(parsed, dict):
            parsed = {}
        stored = dict(parsed)
        stored.pop("rate_limited", None)
        self._at[client_order_id] = self._monotonic()
        self._cache[client_order_id] = stored
        return dict(stored)

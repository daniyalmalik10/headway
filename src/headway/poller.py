"""A polite HTTP poller for the VBB GTFS-RT feed.

VBB's terms: at most 7 requests a minute with compression (2 without, from
14 Dec 2026), and a real User-Agent with contact details. Breaking them gets
the client blocked, so the rules are enforced in code, not left to config:

- a rate limiter guarantees the minimum spacing between requests,
- conditional requests (ETag / Last-Modified) let the server answer 304,
- errors back off exponentially with full jitter and honour Retry-After.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime

import httpx


@dataclass
class RateLimiter:
    """Minimum spacing between calls. Simple and easy to reason about."""

    per_minute: int
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    _last: float | None = None

    @property
    def min_interval(self) -> float:
        return 60.0 / self.per_minute

    async def wait(self) -> None:
        now = self.clock()
        if self._last is not None:
            delay = self._last + self.min_interval - now
            if delay > 0:
                await self.sleep(delay)
                now = self.clock()
        self._last = now


@dataclass
class Backoff:
    base_s: float = 10.0
    cap_s: float = 300.0
    rng: random.Random = field(default_factory=random.Random)
    failures: int = 0

    def next_delay(self, retry_after: float | None = None) -> float:
        self.failures += 1
        ceiling = min(self.cap_s, self.base_s * 2 ** (self.failures - 1))
        delay = self.rng.uniform(0, ceiling)  # full jitter
        return max(delay, retry_after or 0.0)

    def reset(self) -> None:
        self.failures = 0


@dataclass(frozen=True)
class FetchResult:
    status: str  # "ok" | "not_modified" | "error"
    body: bytes | None = None
    http_status: int | None = None
    retry_after: float | None = None
    error: str | None = None


class FeedClient:
    def __init__(
        self, url: str, user_agent: str, timeout_s: float, client: httpx.AsyncClient | None = None
    ):
        self.url = url
        self._client = client or httpx.AsyncClient(
            timeout=timeout_s,
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            follow_redirects=True,
        )
        self._etag: str | None = None
        self._last_modified: str | None = None

    async def fetch(self) -> FetchResult:
        headers = {}
        if self._etag:
            headers["If-None-Match"] = self._etag
        if self._last_modified:
            headers["If-Modified-Since"] = self._last_modified
        try:
            r = await self._client.get(self.url, headers=headers)
        except httpx.HTTPError as e:
            return FetchResult("error", error=type(e).__name__)
        if r.status_code == 304:
            return FetchResult("not_modified", http_status=304)
        if r.status_code != 200:
            return FetchResult(
                "error",
                http_status=r.status_code,
                retry_after=_retry_after(r.headers.get("Retry-After")),
                error=f"http_{r.status_code}",
            )
        self._etag = r.headers.get("ETag")
        self._last_modified = r.headers.get("Last-Modified")
        return FetchResult("ok", body=r.content, http_status=200)

    async def aclose(self) -> None:
        await self._client.aclose()


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None

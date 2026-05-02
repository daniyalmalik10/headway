import httpx

from headway.poller import Backoff, FeedClient, RateLimiter


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


async def test_rate_limiter_enforces_vbb_limit():
    clock = FakeClock()
    lim = RateLimiter(per_minute=7, clock=clock, sleep=clock.sleep)
    for _ in range(8):
        await lim.wait()
    assert clock.t >= 60 - 1e-6  # 8 requests need at least 7 intervals of 60/7 s
    assert all(abs(s - 60 / 7) < 1e-9 for s in clock.sleeps)


def test_backoff_is_bounded_and_honours_retry_after():
    import random

    b = Backoff(base_s=10, cap_s=60, rng=random.Random(1))
    delays = [b.next_delay() for _ in range(10)]
    assert all(0 <= d <= 60 for d in delays)
    assert b.next_delay(retry_after=120) >= 120
    b.reset()
    assert b.failures == 0


async def test_client_sends_user_agent_and_uses_etag():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=b"feed", headers={"ETag": '"v1"'})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(
        transport=transport, headers={"User-Agent": "headway-test (me@x)"}
    ) as c:
        client = FeedClient("https://feed/data", "ignored", 5, client=c)
        first = await client.fetch()
        second = await client.fetch()
    assert first.status == "ok" and first.body == b"feed"
    assert second.status == "not_modified"
    assert seen[0].headers["user-agent"] == "headway-test (me@x)"


async def test_client_reports_errors_with_retry_after():
    transport = httpx.MockTransport(lambda r: httpx.Response(429, headers={"Retry-After": "30"}))
    async with httpx.AsyncClient(transport=transport) as c:
        res = await FeedClient("https://feed/data", "ua", 5, client=c).fetch()
    assert (res.status, res.http_status, res.retry_after) == ("error", 429, 30.0)


async def test_client_survives_network_errors():
    def boom(req):
        raise httpx.ConnectTimeout("slow", request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as c:
        res = await FeedClient("https://feed/data", "ua", 5, client=c).fetch()
    assert res.status == "error" and res.error == "ConnectTimeout"

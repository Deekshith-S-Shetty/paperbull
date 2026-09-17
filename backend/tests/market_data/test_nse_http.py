from pathlib import Path

import httpx
import pytest
import respx

from paperbull.market_data.nse.http import NotPublished, NseBlocked, NseHttp

URL = "https://nsearchives.nseindia.com/content/cm/file.csv.zip"


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make(tmp_path: Path, t: FakeTime, **kw: float) -> NseHttp:
    return NseHttp(tmp_path, sleep=t.sleep, monotonic=t.monotonic, **kw)  # type: ignore[arg-type]


@respx.mock
async def test_get_bytes_sends_browser_headers_and_caches(tmp_path: Path) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, content=b"data"))
    t = FakeTime()
    async with make(tmp_path, t) as http:
        assert await http.get_bytes(URL, cache=True) == b"data"
        assert await http.get_bytes(URL, cache=True) == b"data"
    assert route.call_count == 1
    sent = route.calls[0].request
    assert "Mozilla" in sent.headers["User-Agent"]
    assert sent.headers["Referer"] == "https://www.nseindia.com/"
    assert (tmp_path / "nse" / "file.csv.zip").read_bytes() == b"data"


@respx.mock
async def test_uncached_requests_always_hit_network(tmp_path: Path) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, content=b"x"))
    async with make(tmp_path, FakeTime()) as http:
        await http.get_bytes(URL, cache=False)
        await http.get_bytes(URL, cache=False)
    assert route.call_count == 2
    assert not (tmp_path / "nse" / "file.csv.zip").exists()


@respx.mock
async def test_404_raises_not_published(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(404))
    async with make(tmp_path, FakeTime()) as http:
        with pytest.raises(NotPublished) as exc:
            await http.get_bytes(URL, cache=True)
    assert exc.value.url == URL


@respx.mock
async def test_403_raises_blocked(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(403))
    async with make(tmp_path, FakeTime()) as http:
        with pytest.raises(NseBlocked):
            await http.get_bytes(URL, cache=False)


@respx.mock
async def test_retries_server_errors_with_backoff(tmp_path: Path) -> None:
    respx.get(URL).mock(
        side_effect=[
            httpx.Response(503),
            httpx.ConnectTimeout("t"),
            httpx.Response(200, content=b"ok"),
        ]
    )
    t = FakeTime()
    async with make(tmp_path, t, min_interval=0.0) as http:
        assert await http.get_bytes(URL, cache=False) == b"ok"
    assert [s for s in t.sleeps if s >= 1] == [1.0, 2.0]


@respx.mock
async def test_gives_up_after_max_attempts(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(500))
    async with make(tmp_path, FakeTime(), min_interval=0.0) as http:
        with pytest.raises(httpx.HTTPStatusError):
            await http.get_bytes(URL, cache=False)


@respx.mock
async def test_enforces_min_interval_between_requests(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"x"))
    t = FakeTime()
    async with make(tmp_path, t, min_interval=0.5) as http:
        await http.get_bytes(URL, cache=False)
        await http.get_bytes(URL, cache=False)
    assert t.sleeps == [0.5]


@respx.mock
async def test_get_json(tmp_path: Path) -> None:
    api = "https://www.nseindia.com/api/holiday-master?type=trading"
    respx.get(api).mock(return_value=httpx.Response(200, json={"CM": []}))
    async with make(tmp_path, FakeTime()) as http:
        assert await http.get_json(api) == {"CM": []}

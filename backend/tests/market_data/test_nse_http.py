from pathlib import Path

import httpx
import pytest
import respx

from paperbull.market_data.nse.http import (
    NotPublished,
    NseBlocked,
    NseHttp,
    UnexpectedContent,
    cache_key,
)

URL = "https://nsearchives.nseindia.com/content/cm/file.csv.zip"
ZIP_MAGIC = b"PK\x03\x04" + b"0" * 20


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
    route = respx.get(URL).mock(return_value=httpx.Response(200, content=ZIP_MAGIC))
    t = FakeTime()
    async with make(tmp_path, t) as http:
        assert await http.get_bytes(URL, cache=True) == ZIP_MAGIC
        assert await http.get_bytes(URL, cache=True) == ZIP_MAGIC
    assert route.call_count == 1
    sent = route.calls[0].request
    assert "Mozilla" in sent.headers["User-Agent"]
    assert sent.headers["Referer"] == "https://www.nseindia.com/"
    assert (tmp_path / "nse" / "file.csv.zip").read_bytes() == ZIP_MAGIC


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
async def test_html_interstitial_on_200_is_not_cached_and_raises(tmp_path: Path) -> None:
    # NSE sometimes answers 200 with an HTML interstitial instead of the zip.
    # It must never be written to the cache -- otherwise every retry reads the
    # poisoned file forever with no network traffic.
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"<html>blocked</html>"))
    async with make(tmp_path, FakeTime()) as http:
        with pytest.raises(UnexpectedContent):
            await http.get_bytes(URL, cache=True)
    assert not (tmp_path / "nse" / "file.csv.zip").exists()


@respx.mock
async def test_valid_zip_still_caches_and_is_reused(tmp_path: Path) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, content=ZIP_MAGIC))
    async with make(tmp_path, FakeTime()) as http:
        assert await http.get_bytes(URL, cache=True) == ZIP_MAGIC
        assert await http.get_bytes(URL, cache=True) == ZIP_MAGIC
    assert route.call_count == 1
    assert (tmp_path / "nse" / "file.csv.zip").read_bytes() == ZIP_MAGIC


@respx.mock
async def test_poisoned_cache_file_is_ignored_and_refetched(tmp_path: Path) -> None:
    # A bad file already on disk (e.g. from before this fix shipped) must not
    # be served -- it should be treated as if there is no cache and refetched.
    cache_path = tmp_path / "nse" / "file.csv.zip"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_bytes(b"<html>blocked</html>")
    route = respx.get(URL).mock(return_value=httpx.Response(200, content=ZIP_MAGIC))
    async with make(tmp_path, FakeTime()) as http:
        assert await http.get_bytes(URL, cache=True) == ZIP_MAGIC
    assert route.call_count == 1
    assert cache_path.read_bytes() == ZIP_MAGIC


@respx.mock
async def test_get_json(tmp_path: Path) -> None:
    api = "https://www.nseindia.com/api/holiday-master?type=trading"
    respx.get(api).mock(return_value=httpx.Response(200, json={"CM": []}))
    async with make(tmp_path, FakeTime()) as http:
        assert await http.get_json(api) == {"CM": []}


def test_cache_key_separates_query_strings() -> None:
    base = "https://www.nseindia.com/api/corporates-corporateActions"
    assert cache_key(f"{base}?from_date=01-01-2026") != cache_key(f"{base}?from_date=01-02-2026")


def test_cache_key_is_never_empty() -> None:
    assert cache_key("https://nsearchives.nseindia.com/content/indices/").strip()


def test_cache_key_matches_bare_filename_for_dated_archives() -> None:
    # Dated archive URLs (bhavcopy, delivery, indices) have no query string --
    # the on-disk cache layout for those must stay exactly the bare filename.
    url = (
        "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv.zip"
    )
    assert cache_key(url) == "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv.zip"

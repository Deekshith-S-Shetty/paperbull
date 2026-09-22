import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlsplit

import httpx

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Referer": "https://www.nseindia.com/",
}


class NotPublished(Exception):
    def __init__(self, url: str) -> None:
        super().__init__(f"not published: {url}")
        self.url = url


class NseBlocked(Exception):
    pass


class UnexpectedContent(Exception):
    pass


_ZIP_MAGIC = b"PK\x03\x04"


def _is_valid_body(url: str, body: bytes) -> bool:
    if url.lower().endswith(".zip"):
        return body.startswith(_ZIP_MAGIC)
    return len(body) > 0


def cache_key(url: str) -> str:
    """A filesystem-safe cache filename for `url`, distinct per query string.

    Dated archive URLs (bhavcopy, delivery, indices) carry no query string, so
    this returns exactly the old bare filename for them -- the on-disk cache
    layout for those is unchanged. A query string is folded in as a short
    hash suffix so two URLs that only differ by query (e.g. a date-ranged API
    call) never collide on the same cache file.
    """
    parsed = urlsplit(url)
    stem = Path(parsed.path).name or parsed.path.strip("/").replace("/", "_") or "root"
    if parsed.query:
        digest = hashlib.sha256(parsed.query.encode()).hexdigest()[:10]
        return f"{stem}.{digest}"
    return stem


class NseHttp:
    def __init__(
        self,
        cache_dir: Path,
        *,
        min_interval: float = 0.5,
        max_attempts: int = 3,
        headers: Mapping[str, str] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cache = cache_dir / "nse"
        self._min_interval = min_interval
        self._max_attempts = max_attempts
        self._headers = dict(headers) if headers is not None else dict(_HEADERS)
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_request: float | None = None
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> Self:
        self._client = httpx.AsyncClient(headers=self._headers, timeout=30.0, follow_redirects=True)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def get_bytes(self, url: str, *, cache: bool) -> bytes:
        path = self._cache / cache_key(url)
        if cache and path.exists():
            cached = await asyncio.to_thread(path.read_bytes)
            if _is_valid_body(url, cached):
                return cached
            # A previously-cached file that fails validation (e.g. an HTML
            # interstitial saved before this check existed) must not be
            # served -- discard it and fall through to a fresh fetch.
            await asyncio.to_thread(path.unlink)
        body = (await self._request(url)).content
        if cache:
            if not _is_valid_body(url, body):
                raise UnexpectedContent(f"unexpected content for {url}: {body[:120]!r}")
            await asyncio.to_thread(self._write, path, body)
        return body

    async def get_json(self, url: str) -> Any:
        response = await self._request(url)
        return json.loads(response.content)

    @staticmethod
    def _write(path: Path, body: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)

    async def _throttle(self) -> None:
        if self._last_request is not None:
            wait = self._min_interval - (self._monotonic() - self._last_request)
            if wait > 0:
                await self._sleep(wait)
        self._last_request = self._monotonic()

    async def _request(self, url: str) -> httpx.Response:
        assert self._client is not None, "use NseHttp as an async context manager"
        for attempt in range(1, self._max_attempts + 1):
            await self._throttle()
            try:
                response = await self._client.get(url)
            except httpx.TransportError:
                if attempt == self._max_attempts:
                    raise
            else:
                if response.status_code == 404:
                    raise NotPublished(url)
                if response.status_code == 403:
                    raise NseBlocked(f"NSE refused the request (403): {url}")
                if response.status_code < 500:
                    response.raise_for_status()
                    return response
                if attempt == self._max_attempts:
                    response.raise_for_status()
            await self._sleep(float(2 ** (attempt - 1)))
        raise AssertionError("unreachable")

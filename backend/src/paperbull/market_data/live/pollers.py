from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

from paperbull.market_data.live.keymap import KeyMap
from paperbull.market_data.live.store import Quote
from paperbull.market_data.upstox.client import UpstoxClient
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import Clock

KeyMapLoader = Callable[[Sequence[int]], Awaitable[KeyMap]]


class UpstoxPoller:
    """Upstox REST LTP polling — the fallback used when the websocket is down.

    Marked `delayed`, not `live`: spec §3.1/§3.3 reserve 🟢 for the Upstox
    *stream*, and REST polling is explicitly a fallback ("🟡 delayed on any
    fallback source"). An LTP snapshot taken every few seconds is also
    genuinely staler than a tick — labelling it live overstated it by up to a
    whole poll interval.
    """

    name = "upstox_rest"
    mode: Literal["delayed"] = "delayed"

    def __init__(self, client: UpstoxClient, keymap: KeyMapLoader, clock: Clock) -> None:
        self._client = client
        self._keymap = keymap
        self._clock = clock

    async def quotes(self, instrument_ids: Sequence[int]) -> list[Quote]:
        keymap = await self._keymap(instrument_ids)
        by_key = keymap.upstox_keys()
        if not by_key:
            return []
        found = await self._client.ltp(list(by_key))
        now = self._clock.now()
        return [
            Quote(
                instrument_id=by_key[key],
                last_price=raw.last_price,
                close_price=raw.close_price,
                volume=raw.volume,
                ts=now,
                source=self.name,
                mode=self.mode,
            )
            for key, raw in found.items()
            if key in by_key
        ]


class YahooPoller:
    """Delayed Yahoo quotes: correct enough to show a chart, never labelled live."""

    name = "yfinance"
    mode: Literal["delayed"] = "delayed"

    def __init__(self, adapter: YFinanceAdapter, keymap: KeyMapLoader) -> None:
        self._adapter = adapter
        self._keymap = keymap

    async def quotes(self, instrument_ids: Sequence[int]) -> list[Quote]:
        keymap = await self._keymap(instrument_ids)
        by_symbol = keymap.yahoo_symbols()
        if not by_symbol:
            return []
        found = await self._adapter.quotes_for_symbols(list(by_symbol))
        return [
            Quote(
                instrument_id=by_symbol[symbol],
                last_price=raw.last_price,
                close_price=raw.close_price,
                volume=None,
                ts=raw.as_of,
                source=self.name,
                mode=self.mode,
            )
            for symbol, raw in found.items()
            if symbol in by_symbol
        ]

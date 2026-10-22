from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.yf.adapter import yahoo_symbol


@dataclass(frozen=True)
class InstrumentKey:
    instrument_id: int
    symbol: str
    series: str
    upstox_key: str | None
    # Carried so `yahoo_symbols()` below can exclude by asset class rather
    # than by accident -- see its own comment.
    asset_class: str


@dataclass(frozen=True)
class KeyMap:
    by_id: dict[int, InstrumentKey]

    def upstox_keys(self) -> dict[str, int]:
        return {k.upstox_key: i for i, k in self.by_id.items() if k.upstox_key}

    def id_for_upstox(self, key: str) -> int | None:
        for instrument_id, entry in self.by_id.items():
            if entry.upstox_key == key:
                return instrument_id
        return None

    def yahoo_symbols(self) -> dict[str, int]:
        """The `.NS` tickers the rate-limited Yahoo poller may ask for.

        An index is excluded **by asset class**, not by its spelling. There
        is no `.NS` ticker for the Nifty 50 (Yahoo serves it as `^NSEI`,
        which this map's `f"{symbol}.NS"` could never produce), so polling
        it would spend the rate budget on a symbol that does not exist --
        and a standing project constraint is not to trigger upstream rate
        limiting.

        Until the M2d fix wave this relied entirely on `yahoo_symbol()`
        refusing "NIFTY 50" for containing a space. That is a real guard
        against unusable symbols and it stays below, but it is not an
        asset-class decision: measured, "NIFTY50" passes it and yields
        "NIFTY50.NS". A rename, or a second index with a regex-clean
        display name, would have walked straight into the polling loop.

        An allowlist (`NSE_EQUITY` only), not a denylist of index classes:
        `f"{symbol}.NS"` *is* the NSE cash-equity ticker convention, so an
        asset class nobody has checked against Yahoo stays out until
        somebody does, rather than entering the rate-limited path by
        default.
        """
        found: dict[str, int] = {}
        for instrument_id, entry in self.by_id.items():
            if entry.asset_class != AssetClass.NSE_EQUITY:
                continue
            try:
                found[yahoo_symbol(entry.symbol, entry.series)] = instrument_id
            except SourceUnavailable:
                continue
        return found


async def load_keymap(sessionmaker: async_sessionmaker[AsyncSession], ids: Sequence[int]) -> KeyMap:
    if not ids:
        return KeyMap({})
    async with sessionmaker() as session:
        rows = await session.scalars(select(Instrument).where(Instrument.id.in_(ids)))
        return KeyMap(
            {
                row.id: InstrumentKey(
                    row.id, row.symbol, row.series, row.upstox_key, row.asset_class
                )
                for row in rows
            }
        )

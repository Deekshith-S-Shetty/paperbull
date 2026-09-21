from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.yf.adapter import yahoo_symbol


@dataclass(frozen=True)
class InstrumentKey:
    instrument_id: int
    symbol: str
    series: str
    upstox_key: str | None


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
        found: dict[str, int] = {}
        for instrument_id, entry in self.by_id.items():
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
            {row.id: InstrumentKey(row.id, row.symbol, row.series, row.upstox_key) for row in rows}
        )

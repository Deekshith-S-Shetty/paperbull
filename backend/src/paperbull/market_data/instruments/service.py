from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument, InstrumentSymbolChange
from paperbull.market_data.nse.parsers import BhavRow, EquityListing
from paperbull.market_data.sessions import AssetClass
from paperbull.market_data.surveillance import SurveillanceFlag
from paperbull.market_data.upstox.instruments import UpstoxUniverse
from paperbull.platform.clock import Clock


@dataclass(frozen=True)
class MasterSyncResult:
    created: int
    updated: int
    symbol_changes: int
    removed_from_master: int


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class InstrumentsService:
    def __init__(self, session: AsyncSession, clock: Clock) -> None:
        self._db = session
        self._clock = clock

    async def by_isins(self, isins: Collection[str]) -> dict[str, Instrument]:
        if not isins:
            return {}
        rows = await self._db.scalars(select(Instrument).where(Instrument.isin.in_(list(isins))))
        return {row.isin: row for row in rows}

    async def get(self, instrument_id: int) -> Instrument | None:
        return await self._db.get(Instrument, instrument_id)

    async def existing_ids(self, instrument_ids: Collection[int]) -> set[int]:
        """Which of `instrument_ids` actually exist. One query, ids only."""
        if not instrument_ids:
            return set()
        rows = await self._db.scalars(
            select(Instrument.id).where(Instrument.id.in_(list(instrument_ids)))
        )
        return set(rows)

    async def count(self) -> int:
        return int(await self._db.scalar(select(func.count()).select_from(Instrument)) or 0)

    def _rename(self, inst: Instrument, symbol: str, day: date) -> bool:
        if inst.symbol == symbol:
            return False
        self._db.add(
            InstrumentSymbolChange(
                instrument_id=inst.id, old_symbol=inst.symbol, new_symbol=symbol, changed_on=day
            )
        )
        inst.symbol = symbol
        return True

    async def sync_equity_master(
        self, listings: Sequence[EquityListing], as_of: date
    ) -> MasterSyncResult:
        now = self._clock.now()
        existing = await self.by_isins([item.isin for item in listings])
        created = updated = changes = 0
        for item in listings:
            inst = existing.get(item.isin)
            if inst is None:
                self._db.add(
                    Instrument(
                        isin=item.isin,
                        symbol=item.symbol,
                        name=item.name,
                        series=item.series,
                        listing_date=item.listing_date,
                        face_value=item.face_value,
                        market_lot=item.market_lot,
                        in_equity_master=True,
                        symbol_as_of=as_of,
                        created_at=now,
                        updated_at=now,
                    )
                )
                created += 1
                continue
            changed = self._rename(inst, item.symbol, as_of)
            changes += int(changed)
            fields = {
                "name": item.name,
                "series": item.series,
                "listing_date": item.listing_date,
                "face_value": item.face_value,
                "market_lot": item.market_lot,
                "in_equity_master": True,
            }
            for key, value in fields.items():
                if getattr(inst, key) != value:
                    setattr(inst, key, value)
                    changed = True
            if as_of > inst.symbol_as_of:
                inst.symbol_as_of = as_of
            if changed:
                inst.updated_at = now
                updated += 1
        await self._db.flush()
        master_isins = [item.isin for item in listings]
        removed = cast(
            "CursorResult[Any]",
            await self._db.execute(
                update(Instrument)
                .where(Instrument.in_equity_master.is_(True), Instrument.isin.not_in(master_isins))
                .values(in_equity_master=False, updated_at=now)
            ),
        )
        return MasterSyncResult(created, updated, changes, removed.rowcount or 0)

    async def ensure_from_bhavcopy(
        self, rows: Sequence[BhavRow], day: date
    ) -> tuple[dict[str, int], int]:
        now = self._clock.now()
        existing = await self.by_isins([row.isin for row in rows])
        created = 0
        for row in rows:
            inst = existing.get(row.isin)
            if inst is None:
                inst = Instrument(
                    isin=row.isin,
                    symbol=row.symbol,
                    name=row.name or row.symbol,
                    series=row.series,
                    in_equity_master=False,
                    symbol_as_of=day,
                    created_at=now,
                    updated_at=now,
                )
                self._db.add(inst)
                existing[row.isin] = inst
                created += 1
            elif day > inst.symbol_as_of:
                self._rename(inst, row.symbol, day)
                inst.series = row.series
                inst.symbol_as_of = day
                inst.updated_at = now
        await self._db.flush()
        return {isin: inst.id for isin, inst in existing.items()}, created

    async def mark_traded(self, instrument_ids: Collection[int], day: date) -> None:
        if not instrument_ids:
            return
        await self._db.execute(
            update(Instrument)
            .where(
                Instrument.id.in_(list(instrument_ids)),
                or_(Instrument.last_traded_on.is_(None), Instrument.last_traded_on < day),
            )
            .values(last_traded_on=day)
        )

    async def search(self, query: str, limit: int) -> list[Instrument]:
        text = query.strip()
        if not text:
            return []
        pattern = _escape_like(text)
        prefix = Instrument.symbol.ilike(f"{pattern}%", escape="\\")
        rows = await self._db.scalars(
            select(Instrument)
            .where(
                # An index is not tradeable and must not surface here --
                # excluded at the query itself, not fetched and filtered
                # afterwards, so the next search surface that copies this
                # query inherits the restriction rather than needing to
                # remember it.
                Instrument.asset_class != AssetClass.NSE_INDEX,
                or_(prefix, Instrument.name.ilike(f"%{pattern}%", escape="\\")),
            )
            .order_by(
                (func.upper(Instrument.symbol) == text.upper()).desc(),
                prefix.desc(),
                Instrument.symbol,
            )
            .limit(limit)
        )
        return list(rows)

    async def apply_upstox(self, universe: UpstoxUniverse) -> int:
        now = self._clock.now()
        existing = await self.by_isins(list(universe.equities))
        matched = 0
        for isin, upstox in universe.equities.items():
            inst = existing.get(isin)
            if inst is None:
                continue
            matched += 1
            changed = False
            for field, value in (
                ("upstox_key", upstox.instrument_key),
                ("tick_size_paise", upstox.tick_size_paise),
                ("exchange_token", upstox.exchange_token),
                ("short_name", upstox.short_name),
            ):
                if getattr(inst, field) != value:
                    setattr(inst, field, value)
                    changed = True
            if inst.market_lot is None and upstox.lot_size is not None:
                inst.market_lot = upstox.lot_size
                changed = True
            if changed:
                inst.updated_at = now
        await self._db.flush()
        return matched

    async def apply_surveillance(
        self, flags: Sequence[SurveillanceFlag], as_of: date
    ) -> tuple[int, int]:
        now = self._clock.now()
        by_isin = {flag.isin: flag for flag in flags}
        existing = await self.by_isins(list(by_isin))
        flagged = 0
        for isin, flag in by_isin.items():
            inst = existing.get(isin)
            if inst is None:
                continue
            flagged += 1
            inst.surveillance = flag.stage
            inst.surveillance_as_of = as_of
            inst.updated_at = now
        cleared = cast(
            "CursorResult[Any]",
            await self._db.execute(
                update(Instrument)
                .where(
                    Instrument.surveillance.is_not(None),
                    Instrument.isin.not_in(list(by_isin) or [""]),
                )
                .values(surveillance=None, surveillance_as_of=None, updated_at=now)
            ),
        )
        await self._db.flush()
        return flagged, cleared.rowcount or 0

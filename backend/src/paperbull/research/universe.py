"""The survivorship-free tradeable universe at a date (§5.7).

A universe built from *today's* instrument list silently drops everything
that has since been delisted or suspended -- disproportionately the losers
-- so every backtested strategy looks better than it actually would have
been. This module exists to make that failure structurally impossible rather
than merely unlikely, via two decisions:

- **`Instrument.is_suspended` never filters this query.** It is a
  *current-state* column -- whether something can be traded *now*, not
  whether it existed on `as_of`. This project has a measured cost for getting
  this the other way round: M2d found that keying `sync_equity_master` on
  the state rather than the transition into/out of it would have frozen
  ~830 live instruments that were never suspended at all (476 SME lines plus
  ~355 EQ-series ETFs and fresh listings -- see
  `InstrumentsService.sync_equity_master`'s docstring). The mirror-image
  mistake here -- filtering a *read* on the current state -- would silently
  delete every since-delisted loser from history instead, which is exactly
  the bias this module exists to prevent.
- **The symbol returned is the symbol in effect on `as_of`, not today's.**
  `Instrument.symbol` is the instrument's *current* name. `symbol_as_of`
  looks like the field for deciding whether that name was already in effect
  on `as_of`, but it is not a reliable signal for that on its own:
  `InstrumentsService.sync_equity_master` advances it on *every* sync once
  `as_of > symbol_as_of`, whether or not a rename happened that sync, and
  `ensure_from_bhavcopy` does the same keyed on the bhavcopy day. So for any
  instrument synced regularly, `symbol_as_of` drifts forward independently
  of when it was last actually renamed, and `as_of < symbol_as_of` ends up
  true for almost any genuinely historical `as_of` -- including instruments
  that were never renamed at all. Comparing against it directly would make
  the common case (no rename) look like the rare one (a pending rename).
  `InstrumentSymbolChange` is the authoritative transition log instead
  (written by `InstrumentsService._rename`, one row per actual rename with
  the exact `changed_on` date), and is what `_historical_symbols` below
  actually consults.
- **An index is excluded.** `asset_class = nse_index` is never tradeable, a
  Global Constraint enforced today at **five** call sites, named rather than
  paraphrased because a paraphrase is what drifted last time and the count is
  what drifted the time after:
  `trading/validation.py:87` (order validation),
  `trading/fills.py:138` (`execute_fill`),
  `trading/watchlist.py:33` (the watchlist),
  `market_data/instruments/service.py:233` (instrument search), and
  `research/backtest.py`'s `_refuse_if_index`, which catches a
  `TargetPosition` naming an index and is the one a new entrant author will
  meet first. **The `WHERE` clause below is not a sixth of those**, and the
  distinction is why this docstring says "guard" for them and not for itself:
  those five **refuse** an index that a caller named, loudly, because naming
  one is a bug; this one **filters**, because an index was never a candidate
  for a universe a `Strategy` trades in the first place (§5.7's benchmark
  entrant reads an index as a return series, never as a position). Dropping a
  row nobody asked for is not the same act as refusing an instruction that
  cannot be carried out.
- **A superseded listing is dropped; a delisted one never is.** When NSE
  moves a company to a new ISIN, the old listing never trades again and the
  company trades on as the new one (`instrument_successions`, S-D). From the
  succession's `effective_date` the old listing is not a member: the company
  is, once, under its successor. That is a supersession, not a delisting, so
  the first bullet's rule is untouched. A listing whose successor is not yet
  effective on `as_of`, or whose succession is `needs_factor`, stays.
- **Funds, ETFs and SME stay in by default.** `dual_momentum` trades ETFs on
  purpose (Ruling 32) and checks its proxies against `universe_at`.
  `equity_shares_only=True` narrows the result to
  `market_data.instruments.models.EQUITY_SHARES`: `INE` ISINs, not SME. The
  index universes pass it (M3e Ruling 6b), because NSE's Nifty indices hold
  equity shares only.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import (
    EQUITY_SHARES,
    Instrument,
    InstrumentSymbolChange,
)
from paperbull.market_data.sessions import AssetClass
from paperbull.research.chains import Successions, succeeded, superseded


@dataclass(frozen=True)
class UniverseMember:
    instrument_id: int
    isin: str
    symbol: str
    asset_class: str


async def universe_at(
    session: AsyncSession,
    as_of: date,
    *,
    successions: Successions | None = None,
    equity_shares_only: bool = False,
) -> list[UniverseMember]:
    """The survivorship-free, point-in-time tradeable universe on `as_of`.

    Every non-index instrument is included regardless of its *current*
    `is_suspended` state -- that state governs whether it can be traded now,
    not whether it existed on `as_of`. `symbol` is resolved to whatever name
    was in effect on `as_of` via the `InstrumentSymbolChange` log, so a
    since-renamed instrument reports its historical name, not today's.

    **An instrument listed after `as_of` is excluded, and the filter is
    null-safe because that detail is the whole difficulty.** A plain
    `listing_date <= as_of` would drop every row whose `listing_date` is
    `NULL` under SQL's three-valued logic -- and `ensure_from_bhavcopy` never
    sets it, so **941 of this database's 3,599 instruments (26%) are NULL**.
    That would be survivorship bias in the opposite direction: silently
    dropping a quarter of the real universe, which is exactly what this
    function exists to prevent. So the bound admits NULL explicitly and only
    excludes an instrument whose listing date is *known* and later than
    `as_of`.

    An earlier version of this function applied no such bound at all, on the
    reasoning that a pre-IPO instrument has no candles, so no price-dependent
    computation could use it. True, and insufficient: this function's job is
    *existence*, and §5.6's equal-weight sizing and §5.7's "top 30" / "top 50"
    selections depend on the universe's **composition**, not only on
    individual prices. A phantom name inflates an `1/N` denominator or a
    percentile rank with no price lookup ever happening, and a bound living
    downstream in `PointInTimeData` cannot see that.

    **A listing superseded by `as_of` is excluded** (see the module
    docstring): one company, one member. The supersession is matched by
    `instrument_successions`, never by symbol, so a company whose symbol and
    ISIN both changed at once is still one member and not two.

    **A listing that continues a predecessor by `as_of` is admitted whatever
    its `listing_date`** (T3-R8). Its first bar is its `effective_date`, and
    six real successors carry a later `listing_date` (LANCER by 1,398 days).
    Without this, the predecessor is dropped as superseded and the successor
    kept out as not yet listed, so a trading company is in neither.

    `successions` (the active rows, already loaded) is for a caller that
    holds them, such as `PointInTimeData`; omitted, they are read here.

    `equity_shares_only` drops funds, ETFs, DVRs and SME listings (see the
    module docstring). It is off by default.
    """
    gone = await superseded(session, as_of, successions=successions)
    continuing = await succeeded(session, as_of, successions=successions)
    query = select(Instrument).where(
        Instrument.asset_class != AssetClass.NSE_INDEX,
        or_(
            Instrument.listing_date.is_(None),
            Instrument.listing_date <= as_of,
            Instrument.id.in_(continuing),
        ),
    )
    if equity_shares_only:
        query = query.where(*EQUITY_SHARES)
    rows = (await session.scalars(query)).all()
    instruments = [row for row in rows if row.id not in gone]
    if not instruments:
        return []

    historical_symbols = await _historical_symbols(
        session, [instrument.id for instrument in instruments], as_of
    )
    return [
        UniverseMember(
            instrument_id=instrument.id,
            isin=instrument.isin,
            symbol=historical_symbols.get(instrument.id, instrument.symbol),
            asset_class=instrument.asset_class,
        )
        for instrument in instruments
    ]


async def _historical_symbols(
    session: AsyncSession, instrument_ids: Sequence[int], as_of: date
) -> dict[int, str]:
    """Per instrument, the symbol in effect on `as_of`, for those where it
    differs from the current one.

    For each instrument, find the *earliest* logged rename with
    `changed_on > as_of`: that row's `old_symbol` is whatever was in use
    immediately before that rename fired. Because it is the earliest change
    strictly after `as_of`, no other logged change falls between `as_of` and
    it, so `old_symbol` -- whether that is the instrument's original name or
    the result of some *earlier* rename on or before `as_of` -- is exactly
    what was in effect on `as_of` itself. An instrument absent from the
    returned mapping has had no rename since `as_of`, so its current
    `symbol` is already correct and the caller falls back to it.
    """
    if not instrument_ids:
        return {}
    changes = await session.scalars(
        select(InstrumentSymbolChange)
        .where(
            InstrumentSymbolChange.instrument_id.in_(instrument_ids),
            InstrumentSymbolChange.changed_on > as_of,
        )
        .order_by(InstrumentSymbolChange.changed_on.asc())
    )
    earliest_old_symbol: dict[int, str] = {}
    for change in changes:
        earliest_old_symbol.setdefault(change.instrument_id, change.old_symbol)
    return earliest_old_symbol

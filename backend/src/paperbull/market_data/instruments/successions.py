"""ISIN successions: when one listing is continued by another.

NSE usually issues a new ISIN when a face-value split takes effect, sometimes on
a bonus, a consolidation, a fund-house transfer or an ETF unit split.
`instruments` is keyed by ISIN, so `ensure_from_bhavcopy` creates a second
instrument and one company's history is cut in two. This module decides which
pairs are one listing continued, and records them in `instrument_successions`
(alembic `0022`). It never rewrites an ISIN or merges `instruments` rows:
history keyed by each id must survive.

**The rule (S-A). Price is never the acceptance rule**, because a crash, a
demerger and a split all look alike. A pair (old, new) is accepted
automatically (`rule = 'auto'`) only when every clause holds:

- ``symbol``: they share a symbol, either now or through
  `instrument_symbol_changes` (the same issuer under a renamed symbol);
- ``adjacency``: the old id's last bar is the market session immediately before
  the new id's first bar. **Sessions are built from `nse_equity` candles only**:
  `candles_daily` holds index candles too, and an index-only day is not a
  session;
- ``prefix``: the same 9-character ISIN prefix (country, issuer, security type).
  For mutual-fund ISINs (`INF...`) the prefix names the fund house, not the
  scheme, so the symbol clause is what keeps two ETFs of one AMC apart;
- ``asset_class``: both are `nse_equity`. An index is not tradeable.

**What the dry run lists for review (never stored):**

- a pair that fails exactly one clause, with the clause named;
- two accepted pairs sharing an end, as ``ambiguous``;
- a fund-house re-issue: two `INF` ETFs of one fund house (same 7-character
  `INF` code), adjacent, failing both ``symbol`` and ``prefix``, **listed only
  when NSE's own `prev_close` on the successor's first bar equals the
  predecessor's last close**. That is the bhavcopy stating continuity, and it
  is what separates a re-issued ETF from its sibling re-issued the same day.

Every candidate carries the `prev_close` signal. **Not listed:** any other pair
failing two or more clauses (a reused symbol after a gap, by an unrelated
issuer), and a candidate whose ends a stored-to-be succession already accounts
for (the A -> C of a chain A -> B -> C). So the review list is not "every
candidate": a true succession failing two clauses outside the fund-house shape
is invisible (RULING 7 of the Task 1 fix round).

**Manual pairs** (`rule = 'manual'`) come only from the committed reviewed file,
`successions_reviewed.yaml`, beside this module. Its validator requires:

- both ISINs to exist as `nse_equity`, with bars;
- `effective_date` to be the successor's first bar;
- adjacency, **or** a gap of at most `MAX_REVIEWED_GAP` sessions in which
  neither ISIN traded, with a `gap_reason` (typically a no-trade ex-date);
- a factor that is null or in (0, 1], **or** above 1 (a consolidation) with a
  `consolidation_record` citing the record;
- **a sanity check** (`_sanity`): the successor's first close over the
  predecessor's last close must lie within [`SANITY_LOW`, `SANITY_HIGH`] of the
  factor the entry implies, and where NSE's `prev_close` states an adjustment
  it must agree within `PREV_TOLERANCE`. It refuses a `"0.01"` typed for
  `"0.1"`. The auto rule never uses it.

**The factor (S-B).** A switch whose first open is outside 0.9-1.1 times the
last close (inclusive band) needs a factor:

- *covered*: a split or bonus with a factor, with `ex_date` after the
  predecessor's last bar and on or before the successor's first (for an
  adjacent pair, the switch day), linked to either listing or linkable by Task
  2's rule (`action_matches_chain`). The succession stores `price_factor NULL`:
  the action is the factor, and it must not be applied twice (S-F);
- *uncovered*: stored `status = 'needs_factor'`, neither stitched by research
  nor applied by the engine, until the reviewed file gives a factor. The dry
  run proposes one -- the ratio snapped to a standard split or bonus ratio --
  marked `UNREVIEWED`, which the validator refuses. **A proposal is a prompt
  for a human to find the record, never a factor.**

A reviewed factor on a covered switch is refused and reported as a conflict.

**Store** inserts with `ON CONFLICT DO NOTHING`, so a `manual` row survives an
auto re-detection. For a row that already exists it **reconciles** to what the
scan says (RULING 1): it promotes `needs_factor` to `active`, takes a changed
reviewed factor, and **clears a stored factor once a corporate action covers
the switch** -- the stand-in is redundant once the record it stood in for is
linked, and keeping both would scale the switch twice. A sweep does the same
for stored rows the scan did not produce. Re-running `store` converges to a
fresh scan. A pair accepted by the rule keeps `rule = 'auto'` even when its
factor came from review: `rule` says how the *pair* was accepted, and
`evidence` says where the factor came from.

`research` and `trading` read this table only through this module's service
functions (spec §2.2, S-J): `successor_of` and `chain_members` for one chain,
and `active_successions`, the whole active table in one query, for research's
bulk reads (ISIN-successions T3-R1). All three see `active` successions only.
`trading`'s migration (Task 4) also reads `successions_into`, which sees every
status (a migrated holding keeps its guards if its succession is later
demoted), and `last_session`, the predecessor's edge of a switch window.

`python -m paperbull.market_data.instruments.successions [--write]`, or
`make successions [WRITE=1]`. **The dry run is the default, inside `SET
TRANSACTION READ ONLY`.** Before `0022` is applied it reads no stored
succession; once the table exists it also prints what `store` would do.

**`candles_daily` is read three ways only** (the 2026-12-05 incident): the
per-instrument first/last bar aggregate, the equity session dates, and
primary-key point lookups. Never a literal list of keys.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import yaml
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import get_settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import (
    Instrument,
    InstrumentSuccession,
    InstrumentSymbolChange,
)
from paperbull.market_data.sessions import AssetClass
from paperbull.platform.clock import Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker

if TYPE_CHECKING:
    # Imported lazily at call time in `_plan_link`, never at module scope:
    # `corporate_actions.service` imports `action_matches_chain` from *this*
    # module, so a top-level import here would be a cycle.
    from paperbull.market_data.corporate_actions.service import LinkReport

log = logging.getLogger("paperbull.market_data.successions")

REVIEWED_PATH = Path(__file__).with_name("successions_reviewed.yaml")

#: The marker the dry run puts on every proposal it prints, and the validator
#: refuses: a pasted proposal is not a reviewed entry until a human replaces
#: its evidence with the record that pins the factor.
UNREVIEWED = "UNREVIEWED"

AUTO = "auto"
MANUAL = "manual"
ACTIVE = "active"
NEEDS_FACTOR = "needs_factor"

#: S-B's continuity band, inclusive at both ends.
BAND_LOW = Decimal("0.9")
BAND_HIGH = Decimal("1.1")

#: RULING 3: the longest no-trade gap a reviewed entry may span, in sessions.
MAX_REVIEWED_GAP = 5

#: RULING 4: a reviewed entry's first-close / last-close, divided by the factor
#: it implies, must lie in [SANITY_LOW, SANITY_HIGH]. Measured 2026-12-05 over
#: every reviewed entry: 0.949 (GROWWSLVR) to 1.200 (PTL, a +20 % first
#: session). 1.20 is the widest single-session circuit band, so [0.75, 4/3]
#: leaves a margin over it and still refuses any 2x or 10x error.
SANITY_LOW = Decimal("0.75")
SANITY_HIGH = Decimal(4) / 3
#: Where NSE's `prev_close` differs from the old close, NSE has stated the
#: adjustment itself (DRCSYSTEMS 38.15 = 381.30 / 10). It must agree with the
#: implied factor to rounding.
PREV_TOLERANCE = Decimal("0.01")

#: The column is NUMERIC(20,10).
FACTOR_PLACES = 10

#: Clause names, in the order a candidate lists them.
SYMBOL = "symbol"
ADJACENCY = "adjacency"
PREFIX = "prefix"
ASSET_CLASS = "asset_class"
AMBIGUOUS = "ambiguous"

#: Standard ratios a proposal snaps to (`qty / factor`). A proposal is only
#: ever a prompt; nothing here is stored.
STANDARD_FACTORS: tuple[tuple[str, Decimal], ...] = (
    ("1:2 split or 1:1 bonus", Decimal(1) / 2),
    ("2:1 bonus", Decimal(1) / 3),
    ("1:4 split or 3:1 bonus", Decimal(1) / 4),
    ("1:5 split or 4:1 bonus", Decimal(1) / 5),
    ("1:10 split", Decimal(1) / 10),
    ("1:20 split", Decimal(1) / 20),
    ("1:10 split and 2:1 bonus", Decimal(1) / 30),
    ("1:50 split", Decimal(1) / 50),
    ("1:100 split", Decimal(1) / 100),
    ("1:2 bonus", Decimal(2) / 3),
    ("1:3 bonus", Decimal(3) / 4),
    ("1:4 bonus", Decimal(4) / 5),
    ("3:2 bonus", Decimal(2) / 5),
    ("10:1 consolidation", Decimal(10)),
    ("100:1 consolidation", Decimal(100)),
)

_REQUIRED = ("predecessor_isin", "successor_isin", "effective_date", "factor", "evidence")
_OPTIONAL = ("symbol", "gap_reason", "consolidation_record")


class ReviewedFileError(ValueError):
    """The reviewed file, or an entry in it, failed validation."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        super().__init__("reviewed successions file rejected:\n  " + "\n  ".join(self.problems))


@dataclass(frozen=True)
class ReviewedSuccession:
    predecessor_isin: str
    successor_isin: str
    effective_date: date
    factor: Decimal | None
    evidence: str
    symbol: str | None = None
    gap_reason: str | None = None
    consolidation_record: str | None = None


@dataclass(frozen=True)
class Succession:
    """A pair accepted for storage, by the rule or by the reviewed file."""

    predecessor_id: int
    successor_id: int
    predecessor_isin: str
    successor_isin: str
    symbol: str
    effective_date: date
    rule: str
    status: str
    price_factor: Decimal | None
    evidence: str
    ratio: Decimal | None
    covered_by: tuple[int, ...] = ()


@dataclass(frozen=True)
class Proposal:
    """A `needs_factor` succession with the dry run's snapped proposal."""

    succession: Succession
    raw_ratio: Decimal
    proposed: Decimal
    label: str


@dataclass(frozen=True)
class Candidate:
    """A pair the rule did not accept, with the clause(s) it failed."""

    predecessor_id: int
    successor_id: int
    predecessor_isin: str
    successor_isin: str
    predecessor_symbol: str
    successor_symbol: str
    last_bar: date
    first_bar: date
    failed: tuple[str, ...]
    ratio: Decimal | None
    prev_continuous: bool | None = None
    gap_sessions: int = 0


@dataclass(frozen=True)
class SuccessionScan:
    auto: list[Succession] = field(default_factory=list)
    manual: list[Succession] = field(default_factory=list)
    needs_factor: list[Proposal] = field(default_factory=list)
    review: list[Candidate] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    rejected_reviewed: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class StoreReport:
    inserted: int
    promoted: int
    skipped: int
    cleared: int = 0
    changed: int = 0


@dataclass(frozen=True)
class StoreChange:
    """One row `store` would write: `insert`, `promote`, `clear` or `change`."""

    kind: str
    predecessor_id: int
    successor_id: int
    before: str
    after: str


@dataclass(frozen=True)
class ChainLink:
    """One member of a chain, root first.

    `effective_date` is the date this member succeeded its predecessor (None
    for the root); `price_factor` is the reviewed factor at that switch (None
    when there is none or a linked action carries it).
    """

    instrument_id: int
    effective_date: date | None
    price_factor: Decimal | None


# --- the reviewed file -------------------------------------------------------


def _factor(
    value: object, where: str, problems: list[str], *, consolidation: bool
) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str):
        problems.append(
            f"{where}: factor must be a quoted decimal string or null, got {type(value).__name__}"
            " (an unquoted YAML number is a float)"
        )
        return None
    try:
        factor = Decimal(value)
    except InvalidOperation:
        problems.append(f"{where}: factor {value!r} is not a decimal")
        return None
    if not factor.is_finite() or factor <= 0 or (factor > 1 and not consolidation):
        problems.append(
            f"{where}: factor {value} must be > 0 and <= 1 "
            "(a consolidation above 1 needs a consolidation_record)"
        )
        return None
    exponent = factor.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > FACTOR_PLACES:
        problems.append(
            f"{where}: factor {value} has more than {FACTOR_PLACES} decimal places "
            "(the column is NUMERIC(20,10))"
        )
        return None
    return factor


def _as_date(value: object, where: str, problems: list[str]) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        problems.append(f"{where}: effective_date {value!r} is not an ISO date")
        return None


def _optional_text(raw: dict[str, Any], key: str, where: str, problems: list[str]) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{where}: {key} must be non-empty text")
        return None
    if UNREVIEWED in value:
        problems.append(f"{where}: {key} still carries the {UNREVIEWED} placeholder")
        return None
    return value.strip()


def parse_reviewed(body: str) -> list[ReviewedSuccession]:
    """Parse and statically validate the reviewed file's text.

    Checks that need the database (ISINs exist, adjacency or a cited gap, the
    effective date, the sanity check) run in `scan`, because they are facts
    about the data, not the file.
    """
    doc = yaml.safe_load(body) or {}
    if not isinstance(doc, dict) or not isinstance(doc.get("successions"), list):
        raise ReviewedFileError(["the file must hold a top-level `successions:` list"])
    problems: list[str] = []
    entries: list[ReviewedSuccession] = []
    seen_pred: set[str] = set()
    seen_succ: set[str] = set()
    for i, raw in enumerate(doc["successions"]):
        where = f"entry {i}"
        if not isinstance(raw, dict):
            problems.append(f"{where}: not a mapping")
            continue
        missing = [k for k in _REQUIRED if k not in raw]
        unknown = [k for k in raw if k not in _REQUIRED + _OPTIONAL]
        if missing or unknown:
            problems.append(f"{where}: missing {missing}, unknown {unknown}")
            continue
        pred, succ = str(raw["predecessor_isin"]), str(raw["successor_isin"])
        where = f"entry {i} ({pred} -> {succ})"
        if len(pred) != 12 or len(succ) != 12 or pred == succ:
            problems.append(f"{where}: two distinct 12-character ISINs are required")
            continue
        evidence = raw["evidence"]
        if not isinstance(evidence, str) or not evidence.strip():
            problems.append(f"{where}: evidence is required")
            continue
        if UNREVIEWED in evidence:
            problems.append(f"{where}: evidence still carries the {UNREVIEWED} placeholder")
            continue
        if pred in seen_pred or succ in seen_succ:
            problems.append(f"{where}: an ISIN appears twice on the same side")
            continue
        seen_pred.add(pred)
        seen_succ.add(succ)
        before = len(problems)
        gap_reason = _optional_text(raw, "gap_reason", where, problems)
        record = _optional_text(raw, "consolidation_record", where, problems)
        factor = _factor(raw["factor"], where, problems, consolidation=record is not None)
        effective = _as_date(raw["effective_date"], where, problems)
        if len(problems) > before or effective is None:
            continue
        if record is not None and (factor is None or factor <= 1):
            problems.append(f"{where}: consolidation_record is only for a factor above 1")
            continue
        symbol = raw.get("symbol")
        entries.append(
            ReviewedSuccession(
                predecessor_isin=pred,
                successor_isin=succ,
                effective_date=effective,
                factor=factor,
                evidence=evidence.strip(),
                symbol=None if symbol is None else str(symbol),
                gap_reason=gap_reason,
                consolidation_record=record,
            )
        )
    if problems:
        raise ReviewedFileError(problems)
    return entries


def load_reviewed(path: Path) -> list[ReviewedSuccession]:
    return parse_reviewed(path.read_text())


# --- the facts a scan reads --------------------------------------------------


@dataclass(frozen=True)
class _Listing:
    id: int
    isin: str
    symbol: str
    asset_class: str
    first: date
    last: date

    @property
    def prefix(self) -> str:
        return self.isin[:9]


@dataclass(frozen=True)
class _Action:
    id: int
    instrument_id: int | None
    isin: str
    symbol: str
    kind: str
    factor: Decimal
    label: str | None = None

    @property
    def name(self) -> str:
        """`#<id>` for a stored row; the record's own label for an `ExtraAction`."""
        return self.label if self.label is not None else f"#{self.id}"


@dataclass(frozen=True)
class _Switch:
    """The two bars either side of a switch."""

    old_close: Decimal
    new_open: Decimal
    new_close: Decimal
    new_prev: Decimal

    @property
    def ratio(self) -> Decimal | None:
        return self.new_open / self.old_close if self.old_close > 0 else None

    @property
    def prev_continuous(self) -> bool:
        return self.new_prev == self.old_close


class _Bars:
    """Primary-key point lookups on `candles_daily`, cached.

    **One lookup per bar, deliberately.** A first version sent every key as
    one row-value `IN ((id, day), ...)` list; against the real hypertable (918
    pairs) its backend was OOM-killed and Postgres restarted every session on
    the owner's live stack (2026-12-05). A point lookup on the primary key
    cannot plan into a chunk-wide scan.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._cache: dict[tuple[int, date], tuple[Decimal, Decimal, Decimal] | None] = {}

    async def bar(self, instrument_id: int, day: date) -> tuple[Decimal, Decimal, Decimal] | None:
        key = (instrument_id, day)
        if key not in self._cache:
            row = (
                await self._session.execute(
                    select(CandleDaily.open, CandleDaily.close, CandleDaily.prev_close).where(
                        CandleDaily.instrument_id == instrument_id,
                        CandleDaily.trade_date == day,
                    )
                )
            ).first()
            self._cache[key] = None if row is None else (row[0], row[1], row[2])
        return self._cache[key]

    async def switch(self, old: _Listing, new: _Listing) -> _Switch | None:
        last = await self.bar(old.id, old.last)
        first = await self.bar(new.id, new.first)
        if last is None or first is None:
            return None
        return _Switch(old_close=last[1], new_open=first[0], new_close=first[1], new_prev=first[2])


def action_matches_chain(
    isin: str, symbol: str, member_isins: Iterable[str], member_symbols: Iterable[str]
) -> bool:
    """S-C's match of a corporate action to a chain: exact ISIN, symbol, or issuer prefix.

    **Task 2's linker must use this same predicate.** `scan` decides a switch
    is covered (no factor stored) by it; a linker that matched more loosely
    would link an action this scan did not count, and a reviewed factor would
    then scale the switch a second time (S-F). `store`'s reconciliation clears
    such a factor on its next run, but only once the action is in the table.

    - The symbol alone suffices: NSE's feed sometimes files a split under a
      placeholder (`IN0000000000`, KSHITIJPOL 2022) or another issuer's ISIN
      (PREMIERPOL 2024). The chain is built only from accepted successions,
      so a symbol reused by an unrelated company after a gap is never a member.
    - The 9-character prefix alone suffices only for an issuer ISIN (`INE`).
      A mutual-fund prefix (`INF`) names the fund house, shared by every ETF
      it runs -- ICICI split several on the same day -- so it never suffices.
    """
    isins = set(member_isins)
    if isin in isins or symbol in set(member_symbols):
        return True
    return isin.startswith("INE") and isin[:9] in {m[:9] for m in isins if m.startswith("INE")}


def _matching(
    actions: Iterable[_Action], ids: set[int], isins: set[str], symbols: frozenset[str]
) -> tuple[_Action, ...]:
    return tuple(
        a
        for a in actions
        if a.instrument_id in ids or action_matches_chain(a.isin, a.symbol, isins, symbols)
    )


@dataclass
class _Facts:
    listings: dict[int, _Listing]
    by_isin: dict[str, _Listing]
    symbols: dict[int, frozenset[str]]
    sessions: list[date]
    actions: dict[date, list[_Action]]
    unbarred_isins: dict[str, str]  # isin -> asset_class, for instruments with no bars

    def next_session(self, day: date) -> date | None:
        i = bisect_right(self.sessions, day)
        return self.sessions[i] if i < len(self.sessions) else None

    def adjacent(self, old: _Listing, new: _Listing) -> bool:
        return self.next_session(old.last) == new.first

    def sessions_between(self, old: _Listing, new: _Listing) -> int:
        """Sessions strictly after the old's last bar and before the new's first."""
        return max(0, bisect_left(self.sessions, new.first) - bisect_right(self.sessions, old.last))

    def covering(self, old: _Listing, new: _Listing) -> tuple[_Action, ...]:
        """Splits/bonuses ex after the old's last bar, up to the new's first, on this chain.

        For an adjacent pair that is the switch day (and any holiday before
        it). For a reviewed gap it is the gap: an ex-date no one traded on.
        """
        found: list[_Action] = []
        day = old.last + timedelta(days=1)
        while day <= new.first:
            found.extend(self.actions.get(day, ()))
            day += timedelta(days=1)
        return _matching(
            found,
            {old.id, new.id},
            {old.isin, new.isin},
            self.symbols[old.id] | self.symbols[new.id],
        )


@dataclass(frozen=True)
class ExtraAction:
    """A split or bonus not yet in `corporate_actions`, for a dry run's coverage check.

    The Task 3b history command's dry run passes the `mf` and `sme` actions it
    has fetched but not stored, so the scan lists the reviewed factors they
    would clash with (RULING 1) before anything is written. `label` names the
    record in the conflict line, in place of a `corporate_actions` id.
    """

    label: str
    isin: str
    symbol: str
    ex_date: date
    kind: str
    factor: Decimal


async def _load_facts(session: AsyncSession, extra: Sequence[ExtraAction] = ()) -> _Facts:
    spans = {
        iid: (first, last)
        for iid, first, last in (
            await session.execute(
                select(
                    CandleDaily.instrument_id,
                    func.min(CandleDaily.trade_date),
                    func.max(CandleDaily.trade_date),
                ).group_by(CandleDaily.instrument_id)
            )
        ).tuples()
    }
    listings: dict[int, _Listing] = {}
    unbarred: dict[str, str] = {}
    for iid, isin, symbol, asset_class in (
        await session.execute(
            select(Instrument.id, Instrument.isin, Instrument.symbol, Instrument.asset_class)
        )
    ).tuples():
        if iid in spans:
            first, last = spans[iid]
            listings[iid] = _Listing(iid, isin, symbol, asset_class, first, last)
        else:
            unbarred[isin] = asset_class
    symbols: dict[int, set[str]] = defaultdict(set)
    for iid, listing in listings.items():
        symbols[iid].add(listing.symbol)
    for iid, old_symbol, new_symbol in (
        await session.execute(
            select(
                InstrumentSymbolChange.instrument_id,
                InstrumentSymbolChange.old_symbol,
                InstrumentSymbolChange.new_symbol,
            )
        )
    ).tuples():
        if iid in listings:
            symbols[iid].update((old_symbol, new_symbol))
    sessions = sorted(
        (
            await session.scalars(
                select(CandleDaily.trade_date)
                .join(Instrument, Instrument.id == CandleDaily.instrument_id)
                .where(Instrument.asset_class == AssetClass.NSE_EQUITY)
                .group_by(CandleDaily.trade_date)
            )
        ).all()
    )
    actions: dict[date, list[_Action]] = defaultdict(list)
    for aid, linked, isin, symbol, ex_date, kind, factor in (
        await session.execute(
            select(
                CorporateAction.id,
                CorporateAction.instrument_id,
                CorporateAction.isin,
                CorporateAction.symbol,
                CorporateAction.ex_date,
                CorporateAction.kind,
                CorporateAction.price_factor,
            ).where(
                CorporateAction.kind.in_([ActionKind.SPLIT.value, ActionKind.BONUS.value]),
                CorporateAction.price_factor.is_not(None),
            )
        )
    ).tuples():
        if factor is not None:
            actions[ex_date].append(_Action(aid, linked, isin, symbol, kind, factor))
    for n, more in enumerate(extra, start=1):
        # A negative id never collides with a stored row; `label` is printed.
        actions[more.ex_date].append(
            _Action(-n, None, more.isin, more.symbol, more.kind, more.factor, more.label)
        )
    return _Facts(
        listings=listings,
        by_isin={listing.isin: listing for listing in listings.values()},
        symbols={iid: frozenset(s) for iid, s in symbols.items()},
        sessions=sessions,
        actions=actions,
        unbarred_isins=unbarred,
    )


def _is_jump(ratio: Decimal | None) -> bool:
    return ratio is not None and not (BAND_LOW <= ratio <= BAND_HIGH)


def _product(actions: Iterable[_Action]) -> Decimal:
    out = Decimal(1)
    for action in actions:
        out *= action.factor
    return out


def _snap(ratio: Decimal) -> tuple[Decimal, str]:
    label, factor = min(STANDARD_FACTORS, key=lambda item: abs(ratio / item[1] - 1))
    return factor.quantize(Decimal(1).scaleb(-FACTOR_PLACES), ROUND_HALF_UP).normalize(), label


def _show(ratio: Decimal | None) -> str:
    return "n/a" if ratio is None else str(ratio.quantize(Decimal("0.0001"), ROUND_HALF_UP))


def _sanity(where: str, switch: _Switch, expected: Decimal) -> str | None:
    """RULING 4: does the switch agree with the factor a reviewed entry implies?"""
    if switch.old_close <= 0:
        return f"{where}: the predecessor's last close is not positive"
    closes = switch.new_close / switch.old_close
    fit = closes / expected
    if not (SANITY_LOW <= fit <= SANITY_HIGH):
        return (
            f"{where}: the switch disagrees with factor {expected.normalize()}: first close "
            f"{switch.new_close} / last close {switch.old_close} = {_show(closes)}, which is "
            f"{_show(fit)} x the factor (allowed {SANITY_LOW} to {_show(SANITY_HIGH)})"
        )
    if not switch.prev_continuous:
        stated = switch.new_prev / switch.old_close
        if abs(stated / expected - 1) > PREV_TOLERANCE:
            return (
                f"{where}: NSE's prev_close {switch.new_prev} states factor {_show(stated)} "
                f"against the last close {switch.old_close}, not {expected.normalize()}"
            )
    return None


# --- the scan ----------------------------------------------------------------


def _failed(facts: _Facts, old: _Listing, new: _Listing) -> tuple[str, ...]:
    failed: list[str] = []
    if not (facts.symbols[old.id] & facts.symbols[new.id]):
        failed.append(SYMBOL)
    if not facts.adjacent(old, new):
        failed.append(ADJACENCY)
    if old.prefix != new.prefix:
        failed.append(PREFIX)
    if old.asset_class != AssetClass.NSE_EQUITY or new.asset_class != AssetClass.NSE_EQUITY:
        failed.append(ASSET_CLASS)
    return tuple(failed)


def _fund_house(listing: _Listing) -> str | None:
    return listing.isin[:7] if listing.isin.startswith("INF") else None


def _candidate_pairs(facts: _Facts) -> set[tuple[int, int]]:
    """Ordered pairs sharing a symbol, an issuer prefix or a fund house, the old ending first."""
    groups: dict[tuple[str, str], set[int]] = defaultdict(set)
    for iid, listing in facts.listings.items():
        groups[("prefix", listing.prefix)].add(iid)
        house = _fund_house(listing)
        if house is not None:
            groups[("house", house)].add(iid)
        for symbol in facts.symbols[iid]:
            groups[("symbol", symbol)].add(iid)
    pairs: set[tuple[int, int]] = set()
    for members in groups.values():
        for o in members:
            for n in members:
                if o != n and facts.listings[n].first > facts.listings[o].last:
                    pairs.add((o, n))
    return pairs


def _is_fund_house_reissue(
    facts: _Facts, old: _Listing, new: _Listing, failed: tuple[str, ...]
) -> bool:
    house = _fund_house(old)
    return failed == (SYMBOL, PREFIX) and house is not None and house == _fund_house(new)


async def _resolve_reviewed(
    facts: _Facts, bars: _Bars, reviewed: Sequence[ReviewedSuccession]
) -> tuple[dict[tuple[int, int], ReviewedSuccession], list[str]]:
    resolved: dict[tuple[int, int], ReviewedSuccession] = {}
    problems: list[str] = []
    for entry in reviewed:
        where = f"{entry.predecessor_isin} -> {entry.successor_isin}"
        ends: list[_Listing] = []
        for isin in (entry.predecessor_isin, entry.successor_isin):
            listing = facts.by_isin.get(isin)
            if listing is None:
                if isin in facts.unbarred_isins:
                    problems.append(f"{where}: {isin} has no daily bars")
                else:
                    problems.append(f"{where}: unknown ISIN {isin}")
            elif listing.asset_class != AssetClass.NSE_EQUITY:
                problems.append(f"{where}: {isin} is {listing.asset_class}, not nse_equity")
            else:
                ends.append(listing)
        if len(ends) != 2:
            continue
        old, new = ends
        if entry.effective_date != new.first:
            problems.append(
                f"{where}: effective_date {entry.effective_date} is not the successor's "
                f"first bar {new.first}"
            )
            continue
        gap = facts.sessions_between(old, new)
        if new.first <= old.last or gap > MAX_REVIEWED_GAP or (gap and entry.gap_reason is None):
            problems.append(
                f"{where}: not adjacent: {old.isin} last bar {old.last}, next session "
                f"{facts.next_session(old.last)}, {new.isin} first bar {new.first} "
                f"({gap} sessions between; a reviewed gap needs gap_reason and at most "
                f"{MAX_REVIEWED_GAP})"
            )
            continue
        if entry.symbol is not None and entry.symbol not in (old.symbol, new.symbol):
            problems.append(
                f"{where}: symbol {entry.symbol} is neither {old.symbol} nor {new.symbol}"
            )
            continue
        switch = await bars.switch(old, new)
        if switch is None:
            problems.append(f"{where}: the switch's bars cannot be read")
            continue
        covering = facts.covering(old, new)
        expected = (
            _product(covering)
            if covering
            else (entry.factor if entry.factor is not None else Decimal(1))
        )
        insane = _sanity(where, switch, expected)
        if insane is not None:
            problems.append(insane)
            continue
        resolved[(old.id, new.id)] = entry
    return resolved, problems


def _auto_evidence(old: _Listing, new: _Listing, ratio: Decimal | None) -> str:
    return (
        f"auto: symbol {old.symbol}, prefix {old.prefix}, last bar {old.last} -> first bar "
        f"{new.first} (next session); switch open/last close {_show(ratio)}"
    )


async def scan(
    session: AsyncSession,
    reviewed: Sequence[ReviewedSuccession] = (),
    *,
    strict: bool = True,
    extra_actions: Sequence[ExtraAction] = (),
) -> SuccessionScan:
    """Detect successions. Read-only: it writes nothing and reads no stored succession.

    `strict` (the CLI) raises `ReviewedFileError` for any reviewed entry the
    data contradicts; the nightly hook runs lenient and reports such entries
    in `rejected_reviewed` instead of letting one stop detection.

    `extra_actions` (Task 3b) adds splits and bonuses that are not stored yet,
    so a dry run sees which switches they would cover and which reviewed
    factors they would refuse. Nothing else passes it.
    """
    facts = await _load_facts(session, extra_actions)
    bars = _Bars(session)
    resolved, problems = await _resolve_reviewed(facts, bars, reviewed)
    if problems and strict:
        raise ReviewedFileError(problems)

    listings = facts.listings
    accepted: list[tuple[int, int]] = []
    single: dict[tuple[int, int], tuple[str, ...]] = {}
    houses: dict[tuple[int, int], tuple[str, ...]] = {}
    for o, n in _candidate_pairs(facts):
        old, new = listings[o], listings[n]
        failed = _failed(facts, old, new)
        if not failed:
            accepted.append((o, n))
        elif len(failed) == 1:
            single[(o, n)] = failed
        elif _is_fund_house_reissue(facts, old, new, failed):
            houses[(o, n)] = failed
    preds: dict[int, int] = defaultdict(int)
    succs: dict[int, int] = defaultdict(int)
    for o, n in accepted:
        preds[o] += 1
        succs[n] += 1
    auto_pairs = [(o, n) for o, n in accepted if preds[o] == 1 and succs[n] == 1]
    for o, n in accepted:
        if preds[o] > 1 or succs[n] > 1:
            single[(o, n)] = (AMBIGUOUS,)

    conflicts: list[str] = []
    manual_pairs = [pair for pair in resolved if pair not in auto_pairs]
    manual_preds = {o for o, _ in manual_pairs}
    manual_succs = {n for _, n in manual_pairs}
    kept_auto: list[tuple[int, int]] = []
    for o, n in auto_pairs:
        if o in manual_preds or n in manual_succs:
            conflicts.append(
                f"reviewed entry overrides auto pair {listings[o].isin} -> {listings[n].isin}"
            )
        else:
            kept_auto.append((o, n))

    consumed_preds = {o for o, _ in kept_auto} | manual_preds
    consumed_succs = {n for _, n in kept_auto} | manual_succs

    def free(pair: tuple[int, int]) -> bool:
        return pair[0] not in consumed_preds and pair[1] not in consumed_succs

    review_pairs = [pair for pair in single if free(pair)]
    house_pairs = [pair for pair in houses if free(pair)]

    result = SuccessionScan(conflicts=conflicts, rejected_reviewed=problems)
    for pairs, rule in ((kept_auto, AUTO), (manual_pairs, MANUAL)):
        for o, n in sorted(pairs, key=lambda p: (listings[p[1]].first, listings[p[0]].symbol)):
            old, new = listings[o], listings[n]
            switch = await bars.switch(old, new)
            ratio = switch.ratio if switch is not None else None
            entry = resolved.get((o, n))
            covering = facts.covering(old, new)
            evidence = (
                _auto_evidence(old, new, ratio)
                if rule == AUTO
                else f"manual (reviewed): {entry.evidence if entry else ''}"
            )
            if entry is not None and rule == MANUAL:
                if entry.gap_reason:
                    evidence += f"; gap: {entry.gap_reason}"
                if entry.consolidation_record:
                    evidence += f"; consolidation record: {entry.consolidation_record}"
            factor: Decimal | None = None
            status = ACTIVE
            if covering:
                evidence += "; covered by " + ", ".join(
                    f"{a.kind} {a.name} ({a.isin}) factor {a.factor.normalize()}" for a in covering
                )
            if entry is not None:
                if rule == AUTO:
                    evidence += f"; reviewed: {entry.evidence}"
                if entry.factor is not None and covering:
                    conflicts.append(
                        f"{old.isin} -> {new.isin}: reviewed factor {entry.factor} refused: "
                        f"{covering[0].kind} {covering[0].name} already covers the switch (S-F)"
                    )
                else:
                    factor = entry.factor
            elif _is_jump(ratio) and not covering:
                status = NEEDS_FACTOR
                evidence += "; uncovered jump: needs a reviewed factor"
            succession = Succession(
                predecessor_id=o,
                successor_id=n,
                predecessor_isin=old.isin,
                successor_isin=new.isin,
                symbol=old.symbol,
                effective_date=new.first,
                rule=rule,
                status=status,
                price_factor=factor,
                evidence=evidence,
                ratio=ratio,
                covered_by=tuple(a.id for a in covering),
            )
            (result.auto if rule == AUTO else result.manual).append(succession)
            if status == NEEDS_FACTOR and ratio is not None:
                proposed, label = _snap(ratio)
                result.needs_factor.append(
                    Proposal(
                        succession,
                        ratio.quantize(Decimal("0.0001"), ROUND_HALF_UP),
                        proposed,
                        label,
                    )
                )
    candidates: list[tuple[tuple[int, int], tuple[str, ...]]] = [
        (pair, single[pair]) for pair in review_pairs
    ]
    for pair in house_pairs:
        candidates.append((pair, houses[pair]))
    for (o, n), failed in sorted(candidates, key=lambda c: (listings[c[0][1]].first, c[0])):
        old, new = listings[o], listings[n]
        switch = await bars.switch(old, new)
        continuous = switch.prev_continuous if switch is not None else None
        if failed == (SYMBOL, PREFIX) and not continuous:
            continue  # a fund-house sibling, not a re-issue: NSE's prev_close says so
        result.review.append(
            Candidate(
                predecessor_id=o,
                successor_id=n,
                predecessor_isin=old.isin,
                successor_isin=new.isin,
                predecessor_symbol=old.symbol,
                successor_symbol=new.symbol,
                last_bar=old.last,
                first_bar=new.first,
                failed=failed,
                ratio=switch.ratio if switch is not None else None,
                prev_continuous=continuous,
                gap_sessions=facts.sessions_between(old, new),
            )
        )
    return result


# --- store: insert, then reconcile -------------------------------------------


@dataclass(frozen=True)
class _Stored:
    successor_id: int
    rule: str
    status: str
    price_factor: Decimal | None
    evidence: str


def _state(status: str, factor: Decimal | None) -> str:
    return f"{status} factor {factor.normalize() if factor is not None else 'null'}"


def _decide(row: _Stored, s: Succession) -> tuple[str, str, Decimal | None] | None:
    """What reconciling `row` to the scan's `s` writes: (kind, status, factor), or nothing.

    - A different pairing for the same predecessor is left alone (skipped).
    - A `manual` row survives an `auto` re-detection, **except** that a factor
      it holds is cleared once a corporate action covers the switch.
    - Otherwise the row converges to the scan: `promote` from `needs_factor`,
      `clear` a factor an action now covers, or `change`.
    """
    if row.successor_id != s.successor_id:
        return None
    if row.rule == MANUAL and s.rule == AUTO:
        if row.price_factor is not None and s.covered_by:
            return ("clear", ACTIVE, None)
        return None
    if row.status == s.status and row.price_factor == s.price_factor:
        return None
    if row.status == NEEDS_FACTOR and s.status == ACTIVE:
        return ("promote", s.status, s.price_factor)
    if row.price_factor is not None and s.price_factor is None and s.covered_by:
        return ("clear", s.status, None)
    return ("change", s.status, s.price_factor)


async def _stale_factors(
    session: AsyncSession, scanned: set[int]
) -> list[tuple[int, int, Decimal, str, tuple[int, ...]]]:
    """Stored rows the scan did not produce whose factor an action now covers.

    The sweep behind RULING 1's convergence: a `manual` row whose file entry
    was removed is not in the scan, yet a covering action must still clear it.
    Small queries only: a stored row, its two instruments, one max(trade_date)
    on one instrument, and actions bounded by `ex_date`.
    """
    out: list[tuple[int, int, Decimal, str, tuple[int, ...]]] = []
    rows = (
        await session.execute(
            select(
                InstrumentSuccession.predecessor_id,
                InstrumentSuccession.successor_id,
                InstrumentSuccession.price_factor,
                InstrumentSuccession.evidence,
                InstrumentSuccession.effective_date,
            ).where(InstrumentSuccession.price_factor.is_not(None))
        )
    ).tuples()
    for pred, succ, factor, evidence, effective in list(rows):
        if pred in scanned or factor is None:
            continue
        ends = (
            await session.execute(
                select(Instrument.id, Instrument.isin, Instrument.symbol).where(
                    Instrument.id.in_([pred, succ])
                )
            )
        ).tuples()
        isins: set[str] = set()
        symbols: set[str] = set()
        for _, isin, symbol in ends:
            isins.add(isin)
            symbols.add(symbol)
        for old_symbol, new_symbol in (
            await session.execute(
                select(InstrumentSymbolChange.old_symbol, InstrumentSymbolChange.new_symbol).where(
                    InstrumentSymbolChange.instrument_id.in_([pred, succ])
                )
            )
        ).tuples():
            symbols.update((old_symbol, new_symbol))
        last = await session.scalar(
            select(func.max(CandleDaily.trade_date)).where(CandleDaily.instrument_id == pred)
        )
        if last is None:
            continue
        actions = [
            _Action(aid, linked, isin, symbol, kind, f)
            for aid, linked, isin, symbol, kind, f in (
                await session.execute(
                    select(
                        CorporateAction.id,
                        CorporateAction.instrument_id,
                        CorporateAction.isin,
                        CorporateAction.symbol,
                        CorporateAction.kind,
                        CorporateAction.price_factor,
                    ).where(
                        CorporateAction.ex_date > last,
                        CorporateAction.ex_date <= effective,
                        CorporateAction.kind.in_([ActionKind.SPLIT.value, ActionKind.BONUS.value]),
                        CorporateAction.price_factor.is_not(None),
                    )
                )
            ).tuples()
            if f is not None
        ]
        covering = _matching(actions, {pred, succ}, isins, frozenset(symbols))
        if covering:
            out.append((pred, succ, factor, evidence, tuple(a.id for a in covering)))
    return out


async def _existing(session: AsyncSession) -> dict[int, _Stored]:
    return {
        pred: _Stored(succ, rule, status, factor, evidence)
        for pred, succ, rule, status, factor, evidence in (
            await session.execute(
                select(
                    InstrumentSuccession.predecessor_id,
                    InstrumentSuccession.successor_id,
                    InstrumentSuccession.rule,
                    InstrumentSuccession.status,
                    InstrumentSuccession.price_factor,
                    InstrumentSuccession.evidence,
                )
            )
        ).tuples()
    }


async def plan_store(session: AsyncSession, found: SuccessionScan) -> list[StoreChange]:
    """What `store` would write, read-only. The dry run prints it once `0022` exists."""
    existing = await _existing(session)
    taken = {row.successor_id for row in existing.values()}
    changes: list[StoreChange] = []
    for s in [*found.auto, *found.manual]:
        row = existing.get(s.predecessor_id)
        after = _state(s.status, s.price_factor)
        if row is None:
            if s.successor_id not in taken:
                changes.append(StoreChange("insert", s.predecessor_id, s.successor_id, "-", after))
            continue
        decided = _decide(row, s)
        if decided is not None:
            kind, status, factor = decided
            changes.append(
                StoreChange(
                    kind,
                    s.predecessor_id,
                    s.successor_id,
                    _state(row.status, row.price_factor),
                    _state(status, factor),
                )
            )
    scanned = {s.predecessor_id for s in [*found.auto, *found.manual]}
    for pred, succ, factor, _, ids in await _stale_factors(session, scanned):
        changes.append(
            StoreChange(
                "clear", pred, succ, _state(ACTIVE, factor), f"active factor null (#{ids[0]})"
            )
        )
    return changes


async def store(session: AsyncSession, found: SuccessionScan, *, clock: Clock) -> StoreReport:
    """Insert, then reconcile (RULING 1). Flushes; the caller commits.

    `INSERT ... ON CONFLICT DO NOTHING` is the insert gate, so a `manual` row
    is never overwritten by an auto re-detection. A row that already exists is
    reconciled to the scan by `_decide`, and `_stale_factors` sweeps stored
    rows the scan did not produce. **A stored factor whose switch a corporate
    action now covers is cleared**, so a switch is never scaled twice.
    Re-running converges to a fresh scan.
    """
    now = clock.now()
    note = f"reconciled {now.date().isoformat()}"
    counts = {"insert": 0, "promote": 0, "clear": 0, "change": 0, "skip": 0}
    for s in [*found.auto, *found.manual]:
        stmt = (
            insert(InstrumentSuccession)
            .values(
                predecessor_id=s.predecessor_id,
                successor_id=s.successor_id,
                effective_date=s.effective_date,
                rule=s.rule,
                status=s.status,
                price_factor=s.price_factor,
                evidence=s.evidence,
                detected_at=now,
            )
            .on_conflict_do_nothing()
        )
        if cast("CursorResult[Any]", await session.execute(stmt)).rowcount:
            counts["insert"] += 1
            continue
        row = (
            await session.execute(
                select(
                    InstrumentSuccession.successor_id,
                    InstrumentSuccession.rule,
                    InstrumentSuccession.status,
                    InstrumentSuccession.price_factor,
                    InstrumentSuccession.evidence,
                ).where(InstrumentSuccession.predecessor_id == s.predecessor_id)
            )
        ).first()
        decided = None if row is None else _decide(_Stored(*row), s)
        if row is None or decided is None:
            counts["skip"] += 1
            continue
        kind, status, factor = decided
        stored = _Stored(*row)
        evidence = (
            stored.evidence if stored.rule == MANUAL and s.rule == AUTO else s.evidence
        ) + f"; {note}: was {_state(stored.status, stored.price_factor)}"
        await session.execute(
            update(InstrumentSuccession)
            .where(InstrumentSuccession.predecessor_id == s.predecessor_id)
            .values(status=status, price_factor=factor, evidence=evidence)
        )
        if kind == "clear":
            log.warning(
                "succession %s -> %s: stored factor %s cleared, an action now covers it",
                s.predecessor_isin,
                s.successor_isin,
                stored.price_factor,
            )
        counts[kind] += 1
    scanned = {s.predecessor_id for s in [*found.auto, *found.manual]}
    for pred, _, factor, evidence, ids in await _stale_factors(session, scanned):
        await session.execute(
            update(InstrumentSuccession)
            .where(InstrumentSuccession.predecessor_id == pred)
            .values(
                status=ACTIVE,
                price_factor=None,
                evidence=f"{evidence}; {note}: factor {factor.normalize()} cleared, "
                f"action #{ids[0]} now covers the switch",
            )
        )
        log.warning("succession from %s: stored factor %s cleared (#%s)", pred, factor, ids[0])
        counts["clear"] += 1
    await session.flush()
    return StoreReport(
        inserted=counts["insert"],
        promoted=counts["promote"],
        skipped=counts["skip"],
        cleared=counts["clear"],
        changed=counts["change"],
    )


async def detect_successions(
    session: AsyncSession, *, clock: Clock, reviewed_path: Path = REVIEWED_PATH
) -> int:
    """The nightly hook (Task 2 wires it): detect, then store. Returns rows written.

    Lenient: a reviewed entry the data does not yet support (its successor's
    ISIN has not appeared) is logged and skipped.
    """
    found = await scan(session, load_reviewed(reviewed_path), strict=False)
    for problem in found.rejected_reviewed:
        log.warning("reviewed succession skipped: %s", problem)
    for conflict in found.conflicts:
        log.warning("succession conflict: %s", conflict)
    report = await store(session, found, clock=clock)
    return report.inserted + report.promoted + report.cleared + report.changed


# --- the service functions research and trading call (S-J) -------------------


async def successor_of(session: AsyncSession, instrument_id: int, *, on: date) -> int | None:
    """The listing continuing `instrument_id`: an active succession effective by `on`.

    None before `effective_date`: research's point-in-time fence rests on it.
    """
    successor: int | None = await session.scalar(
        select(InstrumentSuccession.successor_id).where(
            InstrumentSuccession.predecessor_id == instrument_id,
            InstrumentSuccession.status == ACTIVE,
            InstrumentSuccession.effective_date <= on,
        )
    )
    return successor


async def chain_members(session: AsyncSession, instrument_id: int) -> list[ChainLink]:
    """Every listing joined to `instrument_id` by active successions, root first.

    A `needs_factor` succession is not a link: research does not stitch it
    (S-B). Not fenced by date -- `research/chains.py` applies `as_of`.
    """
    root = instrument_id
    seen = {root}
    while True:
        previous = await session.scalar(
            select(InstrumentSuccession.predecessor_id).where(
                InstrumentSuccession.successor_id == root,
                InstrumentSuccession.status == ACTIVE,
            )
        )
        if previous is None:
            break
        if previous in seen:
            raise RuntimeError(f"instrument_successions has a cycle through {previous}")
        seen.add(previous)
        root = previous
    links = [ChainLink(instrument_id=root, effective_date=None, price_factor=None)]
    current = root
    while True:
        row = (
            await session.execute(
                select(
                    InstrumentSuccession.successor_id,
                    InstrumentSuccession.effective_date,
                    InstrumentSuccession.price_factor,
                ).where(
                    InstrumentSuccession.predecessor_id == current,
                    InstrumentSuccession.status == ACTIVE,
                )
            )
        ).first()
        if row is None:
            return links
        successor, effective, factor = row
        if successor in {link.instrument_id for link in links}:
            raise RuntimeError(f"instrument_successions has a cycle through {successor}")
        links.append(
            ChainLink(instrument_id=successor, effective_date=effective, price_factor=factor)
        )
        current = successor


@dataclass(frozen=True)
class ActiveSuccession:
    """One `active` row of `instrument_successions`, as research reads it."""

    predecessor_id: int
    successor_id: int
    effective_date: date
    price_factor: Decimal | None


async def active_successions(session: AsyncSession) -> list[ActiveSuccession]:
    """Every `active` succession, in one query, for research's bulk reads (S-J).

    `chain_members` walks one chain with a query per link, which is right for
    one instrument and wrong for `universe_at`, which needs every chain on
    every rebalance. The table is small (about 450 rows), so research loads it
    whole and walks it in memory. Like `chain_members`, it sees `active` rows
    only, so a `needs_factor` succession is never a link (S-B), and it is not
    fenced by date: `research/chains.py` applies `as_of`.
    """
    return [
        ActiveSuccession(pred, succ, effective, factor)
        for pred, succ, effective, factor in (
            await session.execute(
                select(
                    InstrumentSuccession.predecessor_id,
                    InstrumentSuccession.successor_id,
                    InstrumentSuccession.effective_date,
                    InstrumentSuccession.price_factor,
                ).where(InstrumentSuccession.status == ACTIVE)
            )
        ).tuples()
    ]


async def successions_into(session: AsyncSession, successor_id: int) -> list[ActiveSuccession]:
    """Every succession continued by `successor_id`, **whatever its status**.

    For `trading`'s RULING 1 guard (ISIN-successions Task 4): a portfolio that
    migrated across a switch keeps owning that switch's window even if the
    succession is later demoted to `needs_factor`, because the holding already
    moved. `active_successions` would hide a demoted row, so this does not
    filter by status. A successor has at most one predecessor
    (`uq_instrument_successions_successor`), so the list has at most one row.
    """
    return [
        ActiveSuccession(pred, succ, effective, factor)
        for pred, succ, effective, factor in (
            await session.execute(
                select(
                    InstrumentSuccession.predecessor_id,
                    InstrumentSuccession.successor_id,
                    InstrumentSuccession.effective_date,
                    InstrumentSuccession.price_factor,
                ).where(InstrumentSuccession.successor_id == successor_id)
            )
        ).tuples()
    ]


async def succession_out_of(session: AsyncSession, predecessor_id: int) -> ActiveSuccession | None:
    """The succession that continues `predecessor_id`, **whatever its status**, or None.

    For `trading` (ISIN-successions Task 4 fix round, I-1): an action filed on
    a listing its holders have already migrated off must follow them, and a
    demoted succession does not move the holding back. The primary key is the
    predecessor, so there is at most one row.
    """
    row = (
        await session.execute(
            select(
                InstrumentSuccession.predecessor_id,
                InstrumentSuccession.successor_id,
                InstrumentSuccession.effective_date,
                InstrumentSuccession.price_factor,
            ).where(InstrumentSuccession.predecessor_id == predecessor_id)
        )
    ).first()
    return None if row is None else ActiveSuccession(row[0], row[1], row[2], row[3])


async def last_session(session: AsyncSession, instrument_id: int) -> date | None:
    """The date of `instrument_id`'s last daily bar, or None. One primary-key range read.

    A switch's window is `(last_session(predecessor), effective_date]`, the
    same window `_stale_factors` and the scan's coverage use.
    """
    last: date | None = await session.scalar(
        select(func.max(CandleDaily.trade_date)).where(CandleDaily.instrument_id == instrument_id)
    )
    return last


# --- the command -------------------------------------------------------------


@dataclass(frozen=True)
class RunReport:
    scan: SuccessionScan
    stored: StoreReport | None
    plan: list[StoreChange] | None = None
    #: Task 2's linker, previewed read-only. Only on a dry run (`write=False`):
    #: `make successions WRITE=1` stores successions, and never itself
    #: re-links corporate actions -- that stays the nightly job's job.
    link: LinkReport | None = None


async def _table_exists(session: AsyncSession) -> bool:
    return bool(
        await session.scalar(
            text("SELECT to_regclass('public.instrument_successions') IS NOT NULL")
        )
    )


async def _plan_link(session: AsyncSession, found: SuccessionScan) -> LinkReport:
    """Lazy import: see the `TYPE_CHECKING` note above for why.

    **I-3.** Without an overlay, `plan_link` reads the *stored*
    `instrument_successions` table, which before any `WRITE=1` is exactly
    what this same dry run is about to recommend storing -- on real data,
    empty, so the printed `relinked` line read 0 against an actual ~1,834.
    `found`'s own would-be `active` pairs (`auto` and `manual` both; a
    `needs_factor` succession is never a link, S-B) stand in for the table,
    so this previews what the *next* `store` would also make relinkable.
    """
    from paperbull.market_data.corporate_actions.service import plan_link

    overlay = [
        (s.predecessor_id, s.successor_id)
        for s in (*found.auto, *found.manual)
        if s.status == ACTIVE
    ]
    return await plan_link(session, overlay_pairs=overlay)


async def run_successions(
    session: AsyncSession, *, clock: Clock, write: bool, reviewed_path: Path = REVIEWED_PATH
) -> RunReport:
    """`make successions [WRITE=1]`. A dry run sets its transaction READ ONLY first.

    So a scan that wrote anyway is refused by Postgres, not merely skipped by
    this process. Once `0022` exists the dry run also plans the store, and
    previews Task 2's corporate-action linker (`link: LinkReport`) -- a
    read-only preview, never the real `link_instruments`, which writes and
    would be refused by the same READ ONLY transaction. The transaction is
    rolled back unless `write`.
    """
    if not write:
        await session.execute(text("SET TRANSACTION READ ONLY"))
    try:
        found = await scan(session, load_reviewed(reviewed_path))
        stored = await store(session, found, clock=clock) if write else None
        table_exists = not write and await _table_exists(session)
        plan = await plan_store(session, found) if table_exists else None
        link = await _plan_link(session, found) if table_exists else None
    except BaseException:
        await session.rollback()
        raise
    if write:
        await session.commit()
    else:
        await session.rollback()
    return RunReport(found, stored, plan, link)


def _yaml_entry(
    symbol: str,
    pred: str,
    succ: str,
    effective: date,
    factor: Decimal | None,
    note: str,
    *,
    gap: int = 0,
) -> list[str]:
    lines = [
        f"  - symbol: {symbol}",
        f"    predecessor_isin: {pred}",
        f"    successor_isin: {succ}",
        f"    effective_date: {effective.isoformat()}",
        f"    factor: {json.dumps(str(factor)) if factor is not None else 'null'}",
        f"    evidence: {json.dumps(f'{UNREVIEWED}: {note}; cite the NSE record that pins this')}",
    ]
    if gap:
        lines.append(f'    gap_reason: "{UNREVIEWED}: {gap} sessions with no trade; why?"')
    return lines


def _prev(flag: bool | None) -> str:
    return {True: "prev ok", False: "prev differs", None: "prev n/a"}[flag]


def render(report: RunReport) -> list[str]:
    """The dry run's printout. The paste-ready YAML block comes last."""
    found = report.scan
    active = sum(1 for s in found.auto if s.status == ACTIVE)
    lines = [
        f"auto: {len(found.auto)} (active {active}, needs_factor "
        f"{len(found.auto) - active}); manual (reviewed): {len(found.manual)}; "
        f"review: {len(found.review)}",
    ]
    if report.stored is not None:
        done = report.stored
        lines.append(
            f"stored: inserted {done.inserted}, promoted {done.promoted}, cleared "
            f"{done.cleared}, changed {done.changed}, skipped {done.skipped}"
        )
    if report.plan is not None:
        kinds: dict[str, int] = defaultdict(int)
        for change in report.plan:
            kinds[change.kind] += 1
        lines.append(
            "store would: "
            + ", ".join(f"{k} {kinds[k]}" for k in ("insert", "promote", "clear", "change"))
        )
        lines.extend(
            f"   {c.kind} {c.predecessor_id} -> {c.successor_id}: {c.before} => {c.after}"
            for c in report.plan
            if c.kind != "insert"
        )
    if report.link is not None:
        from paperbull.market_data.corporate_actions.service import GO_LIVE_DATE as go_live

        link = report.link
        lines.append(
            "would re-link corporate actions (against this scan's own would-store pairs, "
            f"I-3): exact {link.exact}, relinked {link.relinked}, "
            f"still unlinked {link.still_unlinked}"
        )
        if link.post_go_live:
            lines.append(
                f"-- post-go-live relinks (ex_date >= 2026-09-30): {len(link.post_go_live)}"
            )
            lines.extend(
                f"   {r.kind} {r.symbol} {r.isin} ex {r.ex_date} "
                f"{r.old_instrument_id} -> {r.new_instrument_id}"
                for r in link.post_go_live
            )
        lines.append(
            f"would link to a lone listing (pass 3, Task 3b; gated by "
            f"extended_actions_live): {len(link.lone)}"
        )
        lines.extend(
            f"   {a.kind} {a.symbol} {a.isin} ex {a.ex_date} -> {a.instrument_id} "
            f"({a.instrument_isin})"
            for a in link.lone
            # Every split or bonus (each moves a price series), and every
            # action a live holder could be owed; not the historical dividends.
            if a.kind in (ActionKind.SPLIT, ActionKind.BONUS) or a.ex_date >= go_live
        )
    for title, items in (
        ("conflicts", found.conflicts),
        ("rejected reviewed", found.rejected_reviewed),
    ):
        lines.append(f"-- {title}: {len(items)}")
        lines.extend(f"   {item}" for item in items)
    lines.append(f"-- needs_factor proposals: {len(found.needs_factor)} (raw ratio -> standard)")
    for p in found.needs_factor:
        s = p.succession
        lines.append(
            f"   {s.symbol:12} {s.predecessor_isin} -> {s.successor_isin} {s.effective_date} "
            f"raw {_show(p.raw_ratio)} -> {p.proposed} ({p.label})"
        )
    lines.append(f"-- review list: {len(found.review)}")
    for c in found.review:
        lines.append(
            f"   {c.predecessor_symbol}/{c.successor_symbol} {c.predecessor_isin} -> "
            f"{c.successor_isin} last {c.last_bar} first {c.first_bar} "
            f"failed {','.join(c.failed)} ratio {_show(c.ratio)} {_prev(c.prev_continuous)}"
            + (f" gap {c.gap_sessions}" if c.gap_sessions else "")
        )
    lines.append(f"-- paste-ready YAML ({UNREVIEWED}: the validator refuses it until reviewed)")
    lines.append("successions:")
    for p in found.needs_factor:
        s = p.succession
        lines += _yaml_entry(
            s.symbol,
            s.predecessor_isin,
            s.successor_isin,
            s.effective_date,
            p.proposed,
            f"ratio {_show(p.raw_ratio)} suggests {p.label}",
        )
    for c in found.review:
        pasteable = c.failed in ((SYMBOL,), (PREFIX,), (SYMBOL, PREFIX)) or (
            c.failed == (ADJACENCY,) and c.gap_sessions <= MAX_REVIEWED_GAP
        )
        if pasteable:
            proposed = _snap(c.ratio)[0] if _is_jump(c.ratio) and c.ratio is not None else None
            lines += _yaml_entry(
                c.successor_symbol,
                c.predecessor_isin,
                c.successor_isin,
                c.first_bar,
                proposed,
                f"failed {','.join(c.failed)}; ratio {_show(c.ratio)}; {_prev(c.prev_continuous)}",
                gap=c.gap_sessions,
            )
    return lines


async def _main(*, write: bool, reviewed_path: Path) -> None:
    engine = make_engine(get_settings().database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            report = await run_successions(
                session, clock=SystemClock(), write=write, reviewed_path=reviewed_path
            )
    finally:
        await engine.dispose()
    for line in render(report):
        print(line)
    if not write:
        print("# dry run (READ ONLY): nothing written (pass --write to store)")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Detect ISIN successions and store them. Dry run by default, inside a "
            "READ ONLY transaction. Inserts new rows and reconciles existing ones."
        )
    )
    parser.add_argument("--write", action="store_true", help="store (default: dry run)")
    parser.add_argument("--reviewed", type=Path, default=REVIEWED_PATH)
    args = parser.parse_args()
    asyncio.run(_main(write=args.write, reviewed_path=args.reviewed))


if __name__ == "__main__":
    main()

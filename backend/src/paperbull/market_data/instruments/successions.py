"""ISIN successions: when one listing is continued by another.

NSE usually issues a new ISIN when a face-value split takes effect, sometimes on
a bonus, a fund-house transfer or an ETF unit split. `instruments` is keyed by
ISIN, so `ensure_from_bhavcopy` creates a second instrument and one company's
history is cut in two. This module decides which pairs are one listing
continued, and records them in `instrument_successions` (alembic `0022`). It
never rewrites an ISIN or merges `instruments` rows: history keyed by each id
must survive.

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

A pair that fails exactly one clause is a review *candidate*: printed by the
dry run with the clause named, never stored. Two accepted pairs that share an
end are ``ambiguous`` and go to review too. A pair failing two or more clauses
(a reused symbol after a gap, by an unrelated issuer) is not offered at all.
Candidates whose ends a stored-to-be succession already accounts for (the
A -> C of a chain A -> B -> C) are not offered either.

**Manual pairs** (`rule = 'manual'`) come only from the committed reviewed file,
`successions_reviewed.yaml`, beside this module. Its validator requires both
ISINs to exist as `nse_equity`, adjacency to hold, `effective_date` to be the
successor's first bar, and a factor that is absent or in (0, 1].

**The factor (S-B).** A switch whose first open is outside 0.9-1.1 times the
last close (inclusive band) needs a factor:

- *covered*: a split or bonus with a factor, `ex_date` on the switch day,
  linked to either listing or linkable by Task 2's rule (`action_matches_chain`:
  the HDFCBANK shape, or a feed ISIN that is plainly wrong). The succession
  stores `price_factor NULL`:
  the action is the factor, and it must not be applied twice (S-F);
- *uncovered*: stored `status = 'needs_factor'`, neither stitched by research
  nor applied by the engine, until the reviewed file gives a factor. The dry
  run proposes one -- the ratio snapped to a standard split or bonus ratio --
  marked `UNREVIEWED`, which the validator refuses. **A proposal is a prompt
  for a human to find the record, never a factor.**

A reviewed factor on a covered switch is refused and reported as a conflict.

**Store** is insert-only (`ON CONFLICT DO NOTHING`), so a second run inserts
nothing and a `manual` row survives any auto re-detection. Its one update is
the promotion of a `needs_factor` row to `active` when a reviewed entry
arrives. A pair accepted by the rule keeps `rule = 'auto'` even when its
factor came from review: `rule` says how the *pair* was accepted, and
`evidence` says where the factor came from.

`research` and `trading` read this table only through `successor_of` and
`chain_members` (spec §2.2, S-J). Both see `active` successions only.

`python -m paperbull.market_data.instruments.successions [--write]`, or
`make successions [WRITE=1]`. **The dry run is the default, inside `SET
TRANSACTION READ ONLY`**, and it does not read `instrument_successions` at
all, so it runs before `0022` is applied.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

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
)

_REQUIRED = ("predecessor_isin", "successor_isin", "effective_date", "factor", "evidence")
_OPTIONAL = ("symbol",)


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


def _factor(value: object, where: str, problems: list[str]) -> Decimal | None:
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
    if not factor.is_finite() or not (Decimal(0) < factor <= Decimal(1)):
        problems.append(f"{where}: factor {value} must be > 0 and <= 1")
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


def parse_reviewed(body: str) -> list[ReviewedSuccession]:
    """Parse and statically validate the reviewed file's text.

    Checks that need the database (ISINs exist, adjacency, the effective
    date) run in `scan`, because they are facts about the data, not the file.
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
        factor = _factor(raw["factor"], where, problems)
        effective = _as_date(raw["effective_date"], where, problems)
        if len(problems) > before or effective is None:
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

    def covering(self, old: _Listing, new: _Listing) -> _Action | None:
        """A split/bonus on the switch day that is, or Task 2's rule will be, linked to the pair."""
        ids = {old.id, new.id}
        isins = {old.isin, new.isin}
        symbols = self.symbols[old.id] | self.symbols[new.id]
        for action in self.actions.get(new.first, ()):
            if action.instrument_id in ids or action_matches_chain(
                action.isin, action.symbol, isins, symbols
            ):
                return action
        return None


def action_matches_chain(
    isin: str, symbol: str, member_isins: Iterable[str], member_symbols: Iterable[str]
) -> bool:
    """S-C's match of a corporate action to a chain: exact ISIN, symbol, or issuer prefix.

    **Task 2's linker must use this same predicate.** `scan` decides a switch
    is covered (no factor stored) by it; a linker that matched more loosely
    would link an action this scan did not count, and a reviewed factor would
    then scale the switch a second time (S-F).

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


async def _load_facts(session: AsyncSession) -> _Facts:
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
    return _Facts(
        listings=listings,
        by_isin={listing.isin: listing for listing in listings.values()},
        symbols={iid: frozenset(s) for iid, s in symbols.items()},
        sessions=sessions,
        actions=actions,
        unbarred_isins=unbarred,
    )


async def _ratios(
    session: AsyncSession, pairs: Iterable[tuple[_Listing, _Listing]]
) -> dict[tuple[int, int], Decimal]:
    """`new.open(first) / old.close(last)` for each pair.

    **One primary-key lookup per bar, deliberately.** The first version sent
    every key as one row-value `IN ((id, day), ...)` list. Against the real
    `candles_daily` hypertable (918 pairs) that statement's backend was
    OOM-killed, and Postgres restarted every session on the owner's live
    stack (2026-12-05, Task 1 report). A point lookup on the primary key is
    a few hundred microseconds and cannot plan into a chunk-wide scan.
    """
    bars: dict[tuple[int, date], tuple[Decimal, Decimal]] = {}

    async def bar(instrument_id: int, day: date) -> tuple[Decimal, Decimal] | None:
        if (instrument_id, day) not in bars:
            row = (
                await session.execute(
                    select(CandleDaily.open, CandleDaily.close).where(
                        CandleDaily.instrument_id == instrument_id,
                        CandleDaily.trade_date == day,
                    )
                )
            ).first()
            if row is None:
                return None
            bars[(instrument_id, day)] = (row[0], row[1])
        return bars[(instrument_id, day)]

    out: dict[tuple[int, int], Decimal] = {}
    for o, n in pairs:
        last = await bar(o.id, o.last)
        first = await bar(n.id, n.first)
        if last is not None and first is not None and last[1] > 0:
            out[(o.id, n.id)] = first[0] / last[1]
    return out


def _is_jump(ratio: Decimal | None) -> bool:
    return ratio is not None and not (BAND_LOW <= ratio <= BAND_HIGH)


def _snap(ratio: Decimal) -> tuple[Decimal, str]:
    label, factor = min(STANDARD_FACTORS, key=lambda item: abs(ratio / item[1] - 1))
    return factor.quantize(Decimal(1).scaleb(-FACTOR_PLACES), ROUND_HALF_UP).normalize(), label


def _show(ratio: Decimal | None) -> str:
    return "n/a" if ratio is None else str(ratio.quantize(Decimal("0.0001"), ROUND_HALF_UP))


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


def _candidate_pairs(facts: _Facts) -> set[tuple[int, int]]:
    """Ordered pairs sharing a symbol or an issuer prefix, the old ending first."""
    groups: dict[tuple[str, str], set[int]] = defaultdict(set)
    for iid, listing in facts.listings.items():
        groups[("prefix", listing.prefix)].add(iid)
        for symbol in facts.symbols[iid]:
            groups[("symbol", symbol)].add(iid)
    pairs: set[tuple[int, int]] = set()
    for members in groups.values():
        for o in members:
            for n in members:
                if o != n and facts.listings[n].first > facts.listings[o].last:
                    pairs.add((o, n))
    return pairs


def _resolve_reviewed(
    facts: _Facts, reviewed: Sequence[ReviewedSuccession]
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
        if not facts.adjacent(old, new):
            problems.append(
                f"{where}: not adjacent: {old.isin} last bar {old.last}, next session "
                f"{facts.next_session(old.last)}, {new.isin} first bar {new.first}"
            )
            continue
        if entry.symbol is not None and entry.symbol not in (old.symbol, new.symbol):
            problems.append(
                f"{where}: symbol {entry.symbol} is neither {old.symbol} nor {new.symbol}"
            )
            continue
        resolved[(old.id, new.id)] = entry
    return resolved, problems


def _auto_evidence(old: _Listing, new: _Listing, ratio: Decimal | None) -> str:
    return (
        f"auto: symbol {old.symbol}, prefix {old.prefix}, last bar {old.last} -> first bar "
        f"{new.first} (next session); switch open/last close {_show(ratio)}"
    )


async def scan(
    session: AsyncSession, reviewed: Sequence[ReviewedSuccession] = (), *, strict: bool = True
) -> SuccessionScan:
    """Detect successions. Read-only: it writes nothing and reads no stored succession.

    `strict` (the CLI) raises `ReviewedFileError` for any reviewed entry the
    data contradicts; the nightly hook runs lenient and reports such entries
    in `rejected_reviewed` instead of letting one stop detection.
    """
    facts = await _load_facts(session)
    resolved, problems = _resolve_reviewed(facts, reviewed)
    if problems and strict:
        raise ReviewedFileError(problems)

    accepted: list[tuple[int, int]] = []
    single: dict[tuple[int, int], tuple[str, ...]] = {}
    for o, n in _candidate_pairs(facts):
        failed = _failed(facts, facts.listings[o], facts.listings[n])
        if not failed:
            accepted.append((o, n))
        elif len(failed) == 1:
            single[(o, n)] = failed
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
                f"reviewed entry overrides auto pair {facts.listings[o].isin} -> "
                f"{facts.listings[n].isin}"
            )
        else:
            kept_auto.append((o, n))

    consumed_preds = {o for o, _ in kept_auto} | manual_preds
    consumed_succs = {n for _, n in kept_auto} | manual_succs
    review_pairs = [
        pair for pair in single if pair[0] not in consumed_preds and pair[1] not in consumed_succs
    ]

    listings = facts.listings
    ratios = await _ratios(
        session,
        [(listings[o], listings[n]) for o, n in kept_auto + manual_pairs + review_pairs],
    )

    result = SuccessionScan(conflicts=conflicts, rejected_reviewed=problems)
    for pairs, rule in ((kept_auto, AUTO), (manual_pairs, MANUAL)):
        for o, n in sorted(pairs, key=lambda p: (listings[p[1]].first, listings[p[0]].symbol)):
            old, new = listings[o], listings[n]
            ratio = ratios.get((o, n))
            entry = resolved.get((o, n))
            covering = facts.covering(old, new) if _is_jump(ratio) or entry else None
            evidence = (
                _auto_evidence(old, new, ratio)
                if rule == AUTO
                else f"manual (reviewed): {entry.evidence if entry else ''}"
            )
            factor: Decimal | None = None
            status = ACTIVE
            if covering is not None and _is_jump(ratio):
                evidence += (
                    f"; covered by {covering.kind} #{covering.id} ({covering.isin}) ex "
                    f"{new.first} factor {covering.factor.normalize()}"
                )
            if entry is not None:
                if rule == AUTO:
                    evidence += f"; reviewed: {entry.evidence}"
                if entry.factor is not None and covering is not None:
                    conflicts.append(
                        f"{old.isin} -> {new.isin}: reviewed factor {entry.factor} refused: "
                        f"{covering.kind} #{covering.id} already covers the switch (S-F)"
                    )
                else:
                    factor = entry.factor
            elif _is_jump(ratio) and covering is None:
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
    for o, n in sorted(review_pairs, key=lambda p: (listings[p[1]].first, p)):
        old, new = listings[o], listings[n]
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
                failed=single[(o, n)],
                ratio=ratios.get((o, n)),
            )
        )
    return result


# --- store -------------------------------------------------------------------


async def store(session: AsyncSession, found: SuccessionScan, *, clock: Clock) -> StoreReport:
    """Insert-only. Flushes; the caller commits.

    `INSERT ... ON CONFLICT DO NOTHING` is the gate, so an existing row -- a
    `manual` one above all -- is never overwritten by a re-detection. The one
    update promotes a `needs_factor` row to `active` once a reviewed entry
    gives the same pair a factor (or rules it needs none).
    """
    now = clock.now()
    inserted = promoted = skipped = 0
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
            inserted += 1
            continue
        if s.status == ACTIVE:
            promote = cast(
                "CursorResult[Any]",
                await session.execute(
                    update(InstrumentSuccession)
                    .where(
                        InstrumentSuccession.predecessor_id == s.predecessor_id,
                        InstrumentSuccession.successor_id == s.successor_id,
                        InstrumentSuccession.status == NEEDS_FACTOR,
                    )
                    .values(status=ACTIVE, price_factor=s.price_factor, evidence=s.evidence)
                ),
            )
            if promote.rowcount:
                promoted += 1
                continue
        skipped += 1
    await session.flush()
    return StoreReport(inserted, promoted, skipped)


async def detect_successions(
    session: AsyncSession, *, clock: Clock, reviewed_path: Path = REVIEWED_PATH
) -> int:
    """The nightly hook (Task 2 wires it): detect, then store. Returns rows inserted or promoted.

    Lenient: a reviewed entry the data does not yet support (its successor's
    ISIN has not appeared) is logged and skipped.
    """
    found = await scan(session, load_reviewed(reviewed_path), strict=False)
    for problem in found.rejected_reviewed:
        log.warning("reviewed succession skipped: %s", problem)
    for conflict in found.conflicts:
        log.warning("succession conflict: %s", conflict)
    report = await store(session, found, clock=clock)
    return report.inserted + report.promoted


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


# --- the command -------------------------------------------------------------


@dataclass(frozen=True)
class RunReport:
    scan: SuccessionScan
    stored: StoreReport | None


async def run_successions(
    session: AsyncSession, *, clock: Clock, write: bool, reviewed_path: Path = REVIEWED_PATH
) -> RunReport:
    """`make successions [WRITE=1]`. A dry run sets its transaction READ ONLY first.

    So a scan that wrote anyway is refused by Postgres, not merely skipped by
    this process. The dry run reads no stored succession, so it runs before
    `0022` is applied. The transaction is rolled back unless `write`.
    """
    if not write:
        await session.execute(text("SET TRANSACTION READ ONLY"))
    try:
        found = await scan(session, load_reviewed(reviewed_path))
        stored = await store(session, found, clock=clock) if write else None
    except BaseException:
        await session.rollback()
        raise
    if write:
        await session.commit()
    else:
        await session.rollback()
    return RunReport(found, stored)


def _yaml_entry(
    symbol: str, pred: str, succ: str, effective: date, factor: Decimal | None, note: str
) -> list[str]:
    return [
        f"  - symbol: {symbol}",
        f"    predecessor_isin: {pred}",
        f"    successor_isin: {succ}",
        f"    effective_date: {effective.isoformat()}",
        f"    factor: {json.dumps(str(factor)) if factor is not None else 'null'}",
        f"    evidence: {json.dumps(f'{UNREVIEWED}: {note}; cite the NSE record that pins this')}",
    ]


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
            f"stored: inserted {done.inserted}, promoted {done.promoted}, skipped {done.skipped}"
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
            f"failed {','.join(c.failed)} ratio {_show(c.ratio)}"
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
        if c.failed in ((SYMBOL,), (PREFIX,)):
            proposed = _snap(c.ratio)[0] if _is_jump(c.ratio) and c.ratio is not None else None
            lines += _yaml_entry(
                c.successor_symbol,
                c.predecessor_isin,
                c.successor_isin,
                c.first_bar,
                proposed,
                f"failed {c.failed[0]}; ratio {_show(c.ratio)}",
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
            "READ ONLY transaction. Insert-only: never overwrites a stored row."
        )
    )
    parser.add_argument("--write", action="store_true", help="store (default: dry run)")
    parser.add_argument("--reviewed", type=Path, default=REVIEWED_PATH)
    args = parser.parse_args()
    asyncio.run(_main(write=args.write, reviewed_path=args.reviewed))


if __name__ == "__main__":
    main()

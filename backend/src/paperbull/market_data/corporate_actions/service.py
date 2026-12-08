from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import get_settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind, parse_subject
from paperbull.market_data.instruments.models import (
    Instrument,
    InstrumentSuccession,
    InstrumentSymbolChange,
)
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.instruments.successions import ACTIVE, action_matches_chain
from paperbull.market_data.nse.parsers import ParseError, parse_nse_date
from paperbull.market_data.sessions import AssetClass
from paperbull.platform.clock import Clock

#: S-C: the first user portfolio's creation. A re-link whose action's `ex_date`
#: is on or after this date is printed in `LinkReport.post_go_live`, so the
#: owner sees what a live holder could have missed.
GO_LIVE_DATE = date(2026, 9, 30)


@dataclass(frozen=True)
class Relink:
    """One corporate action pass 2 points for the first time, or re-points."""

    action_id: int
    isin: str
    symbol: str
    ex_date: date
    kind: str
    old_instrument_id: int | None
    new_instrument_id: int


@dataclass(frozen=True)
class PendingAction:
    """A corporate action as pass 3 reads it: stored (`action_id`), or about to be (None).

    The history command's dry run previews pass 3 over records it has fetched
    but not stored, so the rule cannot read `corporate_actions` itself.
    """

    action_id: int | None
    isin: str
    symbol: str
    ex_date: date
    kind: str


@dataclass(frozen=True)
class LoneLink:
    """One action pass 3 links to a lone listing by issuer prefix and symbol (Task 3b)."""

    action_id: int | None
    isin: str
    symbol: str
    ex_date: date
    kind: str
    instrument_id: int
    instrument_isin: str


@dataclass(frozen=True)
class LinkReport:
    """What `link_instruments` did (or, from `plan_link`, would do)."""

    exact: int
    relinked: int
    still_unlinked: int
    post_go_live: list[Relink] = field(default_factory=list)
    #: Pass 3 (Task 3b): every action linked to a lone listing, oldest first.
    lone: list[LoneLink] = field(default_factory=list)


@dataclass(frozen=True)
class _Chain:
    """One chain of *accepted* successions, root (oldest predecessor) first."""

    members: tuple[int, ...]
    isins: frozenset[str]
    symbols: frozenset[str]


async def _accepted_chains(
    session: AsyncSession, *, overlay_pairs: Sequence[tuple[int, int]] | None = None
) -> tuple[list[_Chain], set[int]]:
    """Chains built only from `instrument_successions` rows with `status = 'active'`.

    **Never a fresh symbol match** (the Task 2 trap): a reused symbol that
    never went through the accepted rule must not be re-pointed. Returns the
    chains and the set of every predecessor id in them. An existing link to
    one of those ids is not always wrong -- a predecessor's own pre-switch
    actions are correctly linked there, and pass 2 leaves those as a no-op
    (M-3 corrects this docstring's earlier overclaim) -- but it is always
    worth reconsidering, since the predecessor itself never trades again and
    a later action misfiled under its ISIN needs to move on.

    `overlay_pairs` (I-3): the scan's own would-be `active` pairs, read in
    place of the stored table. `plan_link` passes these so a dry run, before
    anything is stored, previews what the *next* `store` would also make
    relinkable -- otherwise it previews against whatever is in the table
    today, which may still be empty.
    """
    if overlay_pairs is not None:
        rows: Sequence[tuple[int, int]] = overlay_pairs
    else:
        rows = (
            (
                await session.execute(
                    select(
                        InstrumentSuccession.predecessor_id, InstrumentSuccession.successor_id
                    ).where(InstrumentSuccession.status == ACTIVE)
                )
            )
            .tuples()
            .all()
        )
    if not rows:
        return [], set()
    successor_of = {p: s for p, s in rows}
    predecessor_ids = set(successor_of)
    has_predecessor = {s for _, s in rows}
    roots = [p for p in successor_of if p not in has_predecessor]
    chains: list[list[int]] = []
    for root in roots:
        members = [root]
        seen = {root}
        current = root
        while current in successor_of:
            current = successor_of[current]
            if current in seen:
                raise RuntimeError(f"instrument_successions has a cycle through {current}")
            seen.add(current)
            members.append(current)
        chains.append(members)

    member_ids = {m for chain in chains for m in chain}
    listings = {
        iid: (isin, symbol)
        for iid, isin, symbol in (
            await session.execute(
                select(Instrument.id, Instrument.isin, Instrument.symbol).where(
                    Instrument.id.in_(member_ids)
                )
            )
        ).tuples()
    }
    history: dict[int, set[str]] = defaultdict(set)
    for iid, old_symbol, new_symbol in (
        await session.execute(
            select(
                InstrumentSymbolChange.instrument_id,
                InstrumentSymbolChange.old_symbol,
                InstrumentSymbolChange.new_symbol,
            ).where(InstrumentSymbolChange.instrument_id.in_(member_ids))
        )
    ).tuples():
        history[iid].update((old_symbol, new_symbol))

    out: list[_Chain] = []
    for members in chains:
        isins = {listings[m][0] for m in members}
        symbols = {listings[m][1] for m in members}
        for m in members:
            symbols |= history.get(m, set())
        out.append(_Chain(tuple(members), frozenset(isins), frozenset(symbols)))
    return out, predecessor_ids


async def _session_calendar(session: AsyncSession) -> list[date]:
    """Every `nse_equity` trading day, loaded once per call (I-4).

    The query `_previous_session` used to run -- one ``MAX(trade_date) WHERE
    trade_date < day`` per *distinct* `ex_date` -- measured at 1,306 queries
    on the real table, each touching the hypertable's full history below
    that date (~5.2M rows, 143 ms warm), for 184-238 s per `plan_link` or
    `link_instruments` call. This loads the whole `nse_equity` session list
    with one ``GROUP BY trade_date`` -- the same shape `successions.py`'s
    `_load_facts` already uses safely -- and every lookup after that is a
    bisection in memory. **Still never an `IN` list against `candles_daily`**
    (the 2026-12-05 incident): a `GROUP BY` plans as an index/seq scan with
    no literal key list, the same class of query Task 1's own dry run runs.
    """
    return sorted(
        (
            await session.scalars(
                select(CandleDaily.trade_date)
                .join(Instrument, Instrument.id == CandleDaily.instrument_id)
                .where(Instrument.asset_class == AssetClass.NSE_EQUITY)
                .group_by(CandleDaily.trade_date)
            )
        ).all()
    )


def _previous_session(calendar: Sequence[date], day: date) -> date | None:
    """The `nse_equity` trading session immediately before `day`, by bisection."""
    i = bisect_left(calendar, day)
    return calendar[i - 1] if i > 0 else None


async def _has_bar(
    session: AsyncSession, instrument_id: int, day: date, cache: dict[tuple[int, date], bool]
) -> bool:
    """Whether `instrument_id` traded on `day`: one primary-key point lookup, cached."""
    key = (instrument_id, day)
    if key not in cache:
        cache[key] = (
            await session.scalar(
                select(CandleDaily.instrument_id).where(
                    CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date == day
                )
            )
        ) is not None
    return cache[key]


async def _relink_candidates(
    session: AsyncSession,
    *,
    skip_action_ids: frozenset[int] = frozenset(),
    old_overrides: Mapping[int, int] | None = None,
    overlay_pairs: Sequence[tuple[int, int]] | None = None,
) -> list[Relink]:
    """What pass 2 would point or re-point, read-only (so `plan_link` can use it unchanged).

    A candidate is a corporate action that is (S-C, widened by I-1):
    - unlinked;
    - linked to the predecessor of an accepted succession (who can never
      trade again); or
    - linked to an instrument **outside every accepted chain** that has no
      bar on the session before `ex_date` (dead at the switch) **and** whose
      own ISIN shares that chain's 9-character `INE` issuer prefix.

    The third arm is SUMEETINDS's real shape: a split correctly, exactly
    linked long ago to an *older* listing of the same issuer that the
    accepted table does not yet chain to -- `scan`'s own coverage check
    (`action_matches_chain` on the action's raw fields) already treats it as
    covering the switch, so leaving it outside the chain means the switch is
    scaled **zero** times, the direction T2-R4 does not cover. The issuer-
    prefix requirement is the guard the plan's trap test needs: a *dead,
    unrelated* company that merely reused the same symbol has a different
    prefix, so it is never pulled in by symbol alone (M-1).

    **`action_matches_chain` -- Task 1's own rule, never a second match --
    decides which chain, if any, an action belongs to.** Among that chain's
    members, the one with a bar on the session immediately before `ex_date`
    is the one a holder actually held on the ex-date: the same test covers
    both Pre-flight 1 shapes (HDFCBANK's jump at the switch and MCX's
    continuous-at-the-switch, S-C).

    `old_overrides` is `plan_link`'s own device, never used by the real
    `link_instruments`: in the real sequential run, pass 1's writes are
    already visible to pass 2 within the same transaction, so a row whose
    own ISIN exactly matches a *predecessor* is re-examined against the
    instrument pass 1 *just* set, not against `NULL`. A read-only preview
    cannot see its own hypothetical write, so it is told what pass 1 would
    have set, for this comparison alone -- otherwise it would double-count
    the row (once as `exact`, again as a no-op `relink`) whenever the exact
    match was already correct.

    `overlay_pairs` (I-3) is forwarded to `_accepted_chains` unchanged.
    """
    chains, predecessor_ids = await _accepted_chains(session, overlay_pairs=overlay_pairs)
    if not chains:
        return []
    overrides = old_overrides or {}
    member_ids = {m for chain in chains for m in chain.members}
    calendar = await _session_calendar(session)
    candidates = (
        await session.execute(
            select(
                CorporateAction.id,
                CorporateAction.instrument_id,
                CorporateAction.isin,
                CorporateAction.symbol,
                CorporateAction.ex_date,
                CorporateAction.kind,
            ).where(
                or_(
                    CorporateAction.instrument_id.is_(None),
                    CorporateAction.instrument_id.in_(predecessor_ids),
                    CorporateAction.instrument_id.not_in(member_ids),
                )
            )
        )
    ).all()
    # Isins for every instrument the loop below might need to check the
    # issuer prefix of: a row's raw link, or (via `old_overrides`) a target
    # pass 1 would set but has not yet, in a read-only preview. A plain `IN`
    # list against `instruments` (a normal table, not the hypertable the
    # 2026-12-05 incident was about), bounded by this call's own candidates.
    needed_ids = {iid for _, iid, *_ in candidates if iid is not None} | set(overrides.values())
    isin_by_id = (
        dict(
            (
                await session.execute(
                    select(Instrument.id, Instrument.isin).where(Instrument.id.in_(needed_ids))
                )
            )
            .tuples()
            .all()
        )
        if needed_ids
        else {}
    )

    bar_cache: dict[tuple[int, date], bool] = {}
    out: list[Relink] = []
    for action_id, old_instrument_id, isin, symbol, ex_date, kind in candidates:
        if action_id in skip_action_ids:
            continue
        effective_old = overrides.get(action_id, old_instrument_id)
        matches = [c for c in chains if action_matches_chain(isin, symbol, c.isins, c.symbols)]
        if len(matches) != 1:
            continue
        chain = matches[0]
        before = _previous_session(calendar, ex_date)
        if before is None:
            continue
        if effective_old is not None and effective_old not in predecessor_ids:
            # The third arm: outside every chain (the SQL above refused
            # anything still chain-linked except a predecessor). Only a
            # dead, same-issuer listing is reconsidered. `effective_old`,
            # not the raw column, so `plan_link`'s own exact-match overrides
            # (an unlinked row pass 1 would point at a dead, same-issuer,
            # non-chain instrument) are gated exactly as the real sequential
            # run would gate them once pass 1 has actually written that link.
            ine_prefixes = {i[:9] for i in chain.isins if i.startswith("INE")}
            linked_isin = isin_by_id.get(effective_old)
            if await _has_bar(session, effective_old, before, bar_cache):
                continue
            if linked_isin is None or linked_isin[:9] not in ine_prefixes:
                continue
        qualifying = [m for m in chain.members if await _has_bar(session, m, before, bar_cache)]
        if len(qualifying) != 1:
            continue
        target = qualifying[0]
        if target == effective_old:
            continue
        out.append(Relink(action_id, isin, symbol, ex_date, kind, effective_old, target))
    return out


async def _exact_candidates(session: AsyncSession) -> dict[int, int]:
    """Action id -> target instrument id, for what pass 1's exact-ISIN match would resolve."""
    rows = await session.execute(
        select(CorporateAction.id, Instrument.id)
        .join(Instrument, Instrument.isin == CorporateAction.isin)
        .where(CorporateAction.instrument_id.is_(None))
    )
    return dict(rows.tuples().all())


def is_record_number(identifier: str) -> bool:
    """Whether an action's `isin` is NSE's SME record number rather than an ISIN.

    NSE's `index=sme` feed puts a numeric record number in the `isin` field:
    644 of 644 records for 2023-2026, and 6 of 6 for January 2023 (measured
    2026-12-06). The number is stable across fetches (GOLDSTAR's two January
    2023 records read 386046 and 386040 in both), so it still serves as the
    `(isin, ex_date, subject)` de-duplication key, but it never names a
    listing: such an action is linked by its symbol alone (pass 3).
    """
    return identifier.isdigit()


async def lone_links(
    session: AsyncSession,
    actions: Sequence[PendingAction],
    *,
    calendar: Sequence[date] | None = None,
) -> list[LoneLink]:
    """Pass 3 (ISIN-successions Task 3b): an orphan action's one listing, read-only.

    An action whose `isin` matches no instrument is linked to an instrument
    when exactly one `nse_equity` instrument
    - carries the action's symbol (now, or through `instrument_symbol_changes`);
    - shares the action's 9-character `INE` issuer prefix, **or** the action's
      `isin` is an SME record number (`is_record_number`), which has none; and
    - has a bar on the session immediately before `ex_date` (the holder's
      listing, the same test pass 2 uses).

    The measured case is TECHM's bonus (ex 2026-11-30), filed under
    `INE669C01028` while TECHM's one listing is `INE669C01036`: 37 split and
    bonus rows had this shape, matching nothing in pass 1 (exact ISIN) or pass
    2 (accepted chains). Each link made here is one that Task 1's
    `action_matches_chain` would accept against that listing as a chain of
    one, since it requires the symbol.

    **Never for a mutual-fund ISIN** (`INF`): its prefix names the fund house,
    not the scheme, so an ETF action links by exact ISIN (pass 1) or through
    an accepted chain (pass 2) only. **Never for a placeholder** such as
    `IN0000000000` (KSHITIJPOL 2022), which names no issuer: chains only.
    """
    known = set(await session.scalars(select(Instrument.isin)))
    isin_of: dict[int, str] = {}
    symbols: dict[int, set[str]] = defaultdict(set)
    for iid, isin, symbol in (
        await session.execute(
            select(Instrument.id, Instrument.isin, Instrument.symbol).where(
                Instrument.asset_class == AssetClass.NSE_EQUITY
            )
        )
    ).tuples():
        isin_of[iid] = isin
        symbols[iid].add(symbol)
    for iid, old_symbol, new_symbol in (
        await session.execute(
            select(
                InstrumentSymbolChange.instrument_id,
                InstrumentSymbolChange.old_symbol,
                InstrumentSymbolChange.new_symbol,
            )
        )
    ).tuples():
        if iid in isin_of:
            symbols[iid].update((old_symbol, new_symbol))
    by_symbol: dict[str, set[int]] = defaultdict(set)
    for iid, names in symbols.items():
        for name in names:
            by_symbol[name].add(iid)

    sessions = calendar if calendar is not None else await _session_calendar(session)
    bar_cache: dict[tuple[int, date], bool] = {}
    out: list[LoneLink] = []
    for action in actions:
        if action.isin in known:
            continue  # pass 1's
        pool = sorted(by_symbol.get(action.symbol, ()))
        if action.isin.startswith("INE"):
            pool = [iid for iid in pool if isin_of[iid][:9] == action.isin[:9]]
        elif not is_record_number(action.isin):
            continue
        if not pool:
            continue
        before = _previous_session(sessions, action.ex_date)
        if before is None:
            continue
        qualifying = [iid for iid in pool if await _has_bar(session, iid, before, bar_cache)]
        if len(qualifying) != 1:
            continue
        target = qualifying[0]
        out.append(
            LoneLink(
                action.action_id,
                action.isin,
                action.symbol,
                action.ex_date,
                action.kind,
                target,
                isin_of[target],
            )
        )
    return sorted(out, key=lambda link: (link.ex_date, link.symbol, link.action_id or 0))


async def _unlinked(session: AsyncSession) -> list[PendingAction]:
    return [
        PendingAction(*row)
        for row in (
            await session.execute(
                select(
                    CorporateAction.id,
                    CorporateAction.isin,
                    CorporateAction.symbol,
                    CorporateAction.ex_date,
                    CorporateAction.kind,
                )
                .where(CorporateAction.instrument_id.is_(None))
                .order_by(CorporateAction.id)
            )
        ).tuples()
    ]


def _post_go_live(relinks: list[Relink]) -> list[Relink]:
    return sorted((r for r in relinks if r.ex_date >= GO_LIVE_DATE), key=lambda r: r.ex_date)


async def plan_link(
    session: AsyncSession, *, overlay_pairs: Sequence[tuple[int, int]] | None = None
) -> LinkReport:
    """Read-only preview of what `link_instruments` would do.

    For `successions.run_successions`'s dry run: it never writes, so it is
    safe inside `SET TRANSACTION READ ONLY`, unlike `link_instruments` itself
    -- and unlike `link_instruments`, it is never gated by `successions_live`
    (M-4): the whole point of a preview is to show what *would* happen,
    including with the flag on.

    `overlay_pairs` (I-3): pass the scan's own would-be `active` pairs (both
    `auto` and `manual`) to preview against those instead of the stored
    table, which may still be empty. Forwarded to `_accepted_chains`.

    An exact ISIN match to a *live chain member* (a current successor) is
    frozen, matching pass 1's "never re-pointed" guarantee -- the real run
    never reconsiders it either, because after pass 1 writes it the row is
    linked to something `_relink_candidates`'s own SQL excludes. Every other
    exact match (to a predecessor, or to anything outside every chain) is
    **not** frozen: it is fed in as `old_overrides`, so pass 2's own gates
    (the predecessor arm, or the dead-and-same-issuer arm, I-1) decide its
    fate exactly as the real sequential run would, once pass 1 has written it.

    Pass 3 (Task 3b) is previewed over what passes 1 and 2 would leave
    unlinked, and, like pass 2, whatever `extended_actions_live` says.
    """
    chains, predecessor_ids = await _accepted_chains(session, overlay_pairs=overlay_pairs)
    member_ids = {m for chain in chains for m in chain.members}
    exact = await _exact_candidates(session)
    frozen = frozenset(
        aid
        for aid, target in exact.items()
        if target in member_ids and target not in predecessor_ids
    )
    overrides = {aid: target for aid, target in exact.items() if aid not in frozen}
    relinks = await _relink_candidates(
        session, skip_action_ids=frozen, old_overrides=overrides, overlay_pairs=overlay_pairs
    )
    # Pass 3 sees what passes 1 and 2 leave unlinked, as in the real run.
    unlinked = await _unlinked(session)
    resolved = set(exact) | {r.action_id for r in relinks}
    lone = await lone_links(session, [a for a in unlinked if a.action_id not in resolved])
    resolved_from_unlinked = len(exact) + sum(1 for r in relinks if r.old_instrument_id is None)
    return LinkReport(
        exact=len(exact),
        relinked=len(relinks),
        still_unlinked=len(unlinked) - resolved_from_unlinked - len(lone),
        post_go_live=_post_go_live(relinks),
        lone=lone,
    )


def _optional_date(value: object) -> date | None:
    text = str(value or "").strip()
    if text in ("", "-"):
        return None
    try:
        return parse_nse_date(text)
    except ParseError:
        return None


def normalise_records(records: Sequence[Mapping[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """NSE records as `corporate_actions` rows, parsed and de-duplicated, without links.

    `upsert_from_nse` stores exactly these; the history command's dry run
    reads them without storing anything.
    """
    values: list[dict[str, Any]] = []
    for record in records:
        isin = str(record.get("isin") or "").strip()
        ex_date = _optional_date(record.get("exDate"))
        subject = " ".join(str(record.get("subject") or "").split())
        if not isin or ex_date is None or not subject:
            continue
        parsed = parse_subject(subject)
        values.append(
            {
                "isin": isin,
                "symbol": str(record.get("symbol") or "").strip(),
                "ex_date": ex_date,
                "record_date": _optional_date(record.get("recDate")),
                "kind": parsed.kind.value,
                "price_factor": parsed.price_factor,
                "dividend_amount": parsed.dividend_amount,
                "subject": subject,
                "created_at": now,
            }
        )
    # NSE returns one record per (symbol, series); a company listed in both
    # EQ and BE yields duplicate (isin, ex_date, subject) rows that would
    # otherwise trip Postgres's cardinality_violation for a multi-row
    # ON CONFLICT hitting the same target twice. Keep the last occurrence.
    # The ETF feed does the same for EQ and BL (NIFTYBEES 2019-12-19).
    deduped: dict[tuple[str, date, str], dict[str, Any]] = {}
    for value in values:
        deduped[(value["isin"], value["ex_date"], value["subject"])] = value
    # One SME record can arrive twice in one response under two record
    # numbers (HECPROJECT, ex 2018-09-19: 287057 and 287122, measured in the
    # Task 3b review). The key above sees two rows, and a split would be
    # stored, and applied, twice. A numbered record is one record per
    # (symbol, ex-date, subject): the smallest number is kept, so a re-fetch
    # picks the same one. `_keep_record_numbers` then prefers a stored number.
    kept: list[dict[str, Any]] = []
    numbered: dict[tuple[str, date, str], dict[str, Any]] = {}
    for value in deduped.values():
        if not is_record_number(value["isin"]):
            kept.append(value)
            continue
        key = (value["symbol"], value["ex_date"], value["subject"])
        held = numbered.get(key)
        if held is None or int(value["isin"]) < int(held["isin"]):
            numbered[key] = value
    return kept + list(numbered.values())


class CorporateActionsService:
    def __init__(self, session: AsyncSession, clock: Clock) -> None:
        self._db = session
        self._clock = clock

    async def upsert_from_nse(self, records: Sequence[Mapping[str, Any]]) -> int:
        values = await self._keep_record_numbers(normalise_records(records, self._clock.now()))
        if not values:
            return 0
        known = await InstrumentsService(self._db, self._clock).by_isins(
            {v["isin"] for v in values}
        )
        for value in values:
            inst = known.get(value["isin"])
            value["instrument_id"] = inst.id if inst else None
        await self._keep_chain_links(values)
        stmt = insert(CorporateAction).values(values)
        # `applied_at` is deliberately absent from this SET: re-ingesting an
        # action must never un-apply it, and NSE's window re-sends every row
        # for about a month, so an applied action is re-upserted daily.
        #
        # **`price_factor` is overwritten, and since M2e that column is an
        # input to a *historical* reconciliation and not only a forward
        # adjustment.** §4.7's invariant 2 is checked as a replay that joins
        # `corporate_action_applications` (what was applied, and when) to this
        # table (by how much) -- so if a stored factor ever changes after the
        # action has been applied, say because `parser.py` is corrected, the
        # replay joins the **new** factor to the **old** application and
        # invariant 2 goes false retroactively, for every portfolio that was
        # adjusted by the old one. The holdings themselves are not re-scaled by
        # anything; only the arithmetic that checks them moves.
        #
        # Not guarded here. **An earlier version of this comment said Postgres
        # forbids a sub-select in an `ON CONFLICT DO UPDATE` clause. That is
        # false** -- measured on this project's own image (PostgreSQL 16.15),
        # where the correlated form is accepted and does exactly the right
        # thing:
        #
        #     ON CONFLICT (isin) DO UPDATE SET price_factor = CASE
        #       WHEN EXISTS (SELECT 1 FROM corporate_action_applications a
        #                    WHERE a.corporate_action_id = corporate_actions.id)
        #       THEN corporate_actions.price_factor      -- applied: freeze it
        #       ELSE excluded.price_factor END           -- not yet: take NSE's
        #
        # (Probed with two rows, one with an application row and one without:
        # the first kept its stored factor, the second took the incoming one.)
        # The real obstacle is narrower and cosmetic: SQLAlchemy's
        # `select(...).exists()` will not auto-correlate against the INSERT
        # target here -- `correlate` and `correlate_except` both leave
        # `corporate_actions` in the subquery's FROM -- so expressing it needs
        # a `text()` fragment in the middle of an otherwise typed statement.
        #
        # What remains true, and is the actual reason this is deferred rather
        # than patched: the column that is *cheapest* to reach, `applied_at`,
        # means only "the sweep ran to completion", so it is NULL during
        # exactly the partially-applied window the hazard is worst in.
        # Freezing on `applied_at IS NOT NULL` alone would be a guard that
        # looked complete and was not. Recorded in the M2e deferred note with
        # three options -- the `CASE` above being the cheapest -- so the fix
        # can be chosen whole rather than half-applied here.
        # `instrument_id`: an exact match wins, as it always did, but a
        # re-ingest with no exact match keeps the link the row already has
        # (Task 3b). NSE re-sends every row for about a month, and before this
        # the 07:30 sync set every pass-2 or pass-3 link back to NULL each
        # morning until the 08:00 link run restored it. With pass 3 gated
        # off, a link made by the reviewed first write would have been lost
        # for good on the next morning's sync. One exception is decided
        # before the statement, in `_keep_chain_links`: an exact match to a
        # superseded predecessor does not displace pass 2's chain link
        # (fix wave W-R1), so `excluded.instrument_id` already carries the
        # stored link for those rows.
        stmt = stmt.on_conflict_do_update(
            constraint="uq_corporate_actions_isin_ex_subject",
            set_={
                "instrument_id": func.coalesce(
                    stmt.excluded.instrument_id, CorporateAction.__table__.c.instrument_id
                ),
                "symbol": stmt.excluded.symbol,
                "record_date": stmt.excluded.record_date,
                "kind": stmt.excluded.kind,
                "price_factor": stmt.excluded.price_factor,
                "dividend_amount": stmt.excluded.dividend_amount,
            },
        )
        await self._db.execute(stmt)
        return len(values)

    async def _keep_chain_links(self, values: list[dict[str, Any]]) -> None:
        """A re-send's exact match to a superseded listing keeps pass 2's chain link (W-R1).

        **The whole-branch review's I-1.** A company that keeps filing under
        its predecessor's ISIN after a switch gets an exact match to that
        predecessor on every re-send. NSE re-sends each row daily for its
        30-days-back, 90-days-ahead window. With the plain `COALESCE` the
        07:30 sync pointed every such row back at the predecessor each
        morning, and pass 2 pointed it forward again at 08:00. If the 08:00
        job failed (it did on 2026-11-27), the 08:45 sweep met a due action
        on a listing nobody holds, found no candidate and stamped it, and
        the dividend or split was lost.

        So when the stored link is a member of an accepted chain and the
        exact match is an accepted succession's **predecessor**, the stored
        link stays. An exact link to a predecessor is exactly the link pass 2
        reconsiders (`_relink_candidates`' second arm), so pass 2 is the
        authority on it, and the stored chain link is pass 2's answer.
        Every other exact match still wins as before: one naming a live
        member is pass 1's own domain, and one naming a listing outside
        every chain is T3b-R4's rule. A row with no stored link, or no exact
        match, is untouched here.

        Two bounded reads: the active successions (about 450 rows) and the
        stored links of this batch's own ISINs, from `corporate_actions` (a
        plain table, never `candles_daily`).
        """
        pairs = (
            (
                await self._db.execute(
                    select(
                        InstrumentSuccession.predecessor_id, InstrumentSuccession.successor_id
                    ).where(InstrumentSuccession.status == ACTIVE)
                )
            )
            .tuples()
            .all()
        )
        predecessors = {p for p, _ in pairs}
        exposed = [v for v in values if v["instrument_id"] in predecessors]
        if not exposed:
            return
        members = predecessors | {s for _, s in pairs}
        stored = {
            (isin, ex_date, subject): instrument_id
            for isin, ex_date, subject, instrument_id in (
                await self._db.execute(
                    select(
                        CorporateAction.isin,
                        CorporateAction.ex_date,
                        CorporateAction.subject,
                        CorporateAction.instrument_id,
                    ).where(CorporateAction.isin.in_({v["isin"] for v in exposed}))
                )
            ).tuples()
        }
        for value in exposed:
            link = stored.get((value["isin"], value["ex_date"], value["subject"]))
            if link is not None and link in members:
                value["instrument_id"] = link

    async def _keep_record_numbers(self, values: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """An SME record re-sent under a new record number keeps the stored one (Task 3b).

        The `(isin, ex_date, subject)` key is what makes a re-send an update.
        For an SME record that `isin` is NSE's record number, measured stable
        but only on two records a day apart. If NSE renumbered one, the re-send
        would insert a second row and the split would be applied twice, to
        research's prices and to a holder. So a numbered record matching a
        stored numbered row by symbol, ex-date and subject takes that row's
        number. One query, bounded by the batch's own symbols. Two numbers for
        one record *within* a batch are already one row by here
        (`normalise_records`).
        """
        numbered = [v for v in values if is_record_number(v["isin"])]
        if not numbered:
            return values
        stored = {
            (symbol, ex_date, subject): isin
            for isin, symbol, ex_date, subject in (
                await self._db.execute(
                    select(
                        CorporateAction.isin,
                        CorporateAction.symbol,
                        CorporateAction.ex_date,
                        CorporateAction.subject,
                    ).where(CorporateAction.symbol.in_({v["symbol"] for v in numbered}))
                )
            ).tuples()
            if is_record_number(isin)
        }
        for value in numbered:
            value["isin"] = stored.get(
                (value["symbol"], value["ex_date"], value["subject"]), value["isin"]
            )
        # A batch number mapped onto a stored one may now share its key.
        return list({(v["isin"], v["ex_date"], v["subject"]): v for v in values}.values())

    async def link_instruments(self, *, lone: bool | None = None) -> LinkReport:
        """Pass 1: exact ISIN match, unchanged. Pass 2: follows accepted successions (S-C).

        Pass 2 reconsiders a row that is unlinked, linked to the predecessor
        of an accepted succession (who can never trade again), or linked to
        a dead, same-issuer listing outside every chain (I-1). A row pass 1
        *just* linked exactly, this same call, is not exempt from that
        reconsideration if the target was a predecessor or outside every
        chain -- only a live chain member (a current successor) is pass 1's
        permanent, uncontested domain. It never touches `applied_at`, and
        never widens `action_matches_chain` itself.

        **Pass 2 is gated by `settings.successions_live`, the same gate
        `jobs.py` puts on detection** (M-4, controller RULING, 2026-12-05):
        with `instrument_successions` populated (after `WRITE=1`), pass 2
        would otherwise re-point corporate actions on every
        `sync_instruments`/`eod_ingest`/`backfill_day` tick regardless of the
        flag, which only ever gated *detection*. Pass 1's exact links are
        unaffected -- they carry no judgement about chains at all.

        **Pass 3 (Task 3b) links an orphan to a lone listing** (`lone_links`),
        after pass 2, so an accepted chain always decides first. It is gated by
        `settings.extended_actions_live`; `lone=True` runs it regardless, which
        only the history command's reviewed `--write` does.
        """
        exact_result = cast(
            "CursorResult[Any]",
            await self._db.execute(
                update(CorporateAction)
                .where(
                    CorporateAction.instrument_id.is_(None), CorporateAction.isin == Instrument.isin
                )
                .values(instrument_id=Instrument.id)
            ),
        )
        exact = exact_result.rowcount or 0
        settings = get_settings()
        relinks = await _relink_candidates(self._db) if settings.successions_live else []
        for relink in relinks:
            await self._db.execute(
                update(CorporateAction)
                .where(CorporateAction.id == relink.action_id)
                .values(instrument_id=relink.new_instrument_id)
            )
        found: list[LoneLink] = []
        if settings.extended_actions_live if lone is None else lone:
            found = await lone_links(self._db, await _unlinked(self._db))
            for link in found:
                await self._db.execute(
                    update(CorporateAction)
                    .where(CorporateAction.id == link.action_id)
                    .values(instrument_id=link.instrument_id)
                )
        still_unlinked = (
            await self._db.scalar(
                select(func.count())
                .select_from(CorporateAction)
                .where(CorporateAction.instrument_id.is_(None))
            )
        ) or 0
        return LinkReport(
            exact=exact,
            relinked=len(relinks),
            still_unlinked=still_unlinked,
            post_go_live=_post_go_live(relinks),
            lone=found,
        )

    async def price_factors(self, instrument_id: int) -> list[tuple[date, Decimal]]:
        return [
            (ex_date, factor)
            for ex_date, _, factor in await self.price_factor_actions(instrument_id)
        ]

    async def price_factor_actions(self, instrument_id: int) -> list[tuple[date, str, Decimal]]:
        """`price_factors` with each row's kind: `(ex_date, kind, factor)`, by `ex_date`, then id.

        The kind is what tells one split filed under two ISINs from a split
        and a bonus on the same day (fix wave W-R4, `research/pit.py`).
        """
        rows = await self._db.execute(
            select(CorporateAction.ex_date, CorporateAction.kind, CorporateAction.price_factor)
            .where(
                CorporateAction.instrument_id == instrument_id,
                CorporateAction.kind.in_([ActionKind.SPLIT.value, ActionKind.BONUS.value]),
                CorporateAction.price_factor.is_not(None),
            )
            .order_by(CorporateAction.ex_date, CorporateAction.id)
        )
        return [
            (ex_date, kind, factor) for ex_date, kind, factor in rows.tuples() if factor is not None
        ]

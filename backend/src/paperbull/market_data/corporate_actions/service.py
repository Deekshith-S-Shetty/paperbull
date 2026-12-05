from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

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
class LinkReport:
    """What `link_instruments` did (or, from `plan_link`, would do)."""

    exact: int
    relinked: int
    still_unlinked: int
    post_go_live: list[Relink] = field(default_factory=list)


@dataclass(frozen=True)
class _Chain:
    """One chain of *accepted* successions, root (oldest predecessor) first."""

    members: tuple[int, ...]
    isins: frozenset[str]
    symbols: frozenset[str]


async def _accepted_chains(session: AsyncSession) -> tuple[list[_Chain], set[int]]:
    """Chains built only from `instrument_successions` rows with `status = 'active'`.

    **Never a fresh symbol match** (the Task 2 trap): a reused symbol that
    never went through the accepted rule must not be re-pointed. Returns the
    chains and the set of every predecessor id in them -- an existing link to
    one of those ids is necessarily stale, since an accepted succession's
    predecessor never trades again (S-C).
    """
    rows = (
        await session.execute(
            select(InstrumentSuccession.predecessor_id, InstrumentSuccession.successor_id).where(
                InstrumentSuccession.status == ACTIVE
            )
        )
    ).all()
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


async def _previous_session(
    session: AsyncSession, day: date, cache: dict[date, date | None]
) -> date | None:
    """The `nse_equity` trading session immediately before `day`.

    **Bound by a date range, never an `IN` list against `candles_daily`**
    (the 2026-12-05 incident this plan's dispatch records): one
    ``MAX(trade_date) WHERE trade_date < day`` per distinct `ex_date`, cached
    across every action that shares one.
    """
    if day not in cache:
        cache[day] = await session.scalar(
            select(func.max(CandleDaily.trade_date))
            .join(Instrument, Instrument.id == CandleDaily.instrument_id)
            .where(Instrument.asset_class == AssetClass.NSE_EQUITY, CandleDaily.trade_date < day)
        )
    return cache[day]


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
) -> list[Relink]:
    """What pass 2 would point or re-point, read-only (so `plan_link` can use it unchanged).

    A candidate is a corporate action that is either unlinked, or linked to
    the predecessor of an accepted succession (the only link pass 1 could
    have made that is now stale). **`action_matches_chain` -- Task 1's own
    rule, never a second match -- decides which chain, if any, it belongs
    to.** Among that chain's members, the one with a bar on the session
    immediately before `ex_date` is the one a holder actually held on the
    ex-date: the same test covers both Pre-flight 1 shapes (HDFCBANK's jump
    at the switch and MCX's continuous-at-the-switch, S-C).

    `old_overrides` is `plan_link`'s own device, never used by the real
    `link_instruments`: in the real sequential run, pass 1's writes are
    already visible to pass 2 within the same transaction, so a row whose
    own ISIN exactly matches a *predecessor* is re-examined against the
    instrument pass 1 *just* set, not against `NULL`. A read-only preview
    cannot see its own hypothetical write, so it is told what pass 1 would
    have set, for this comparison alone -- otherwise it would double-count
    the row (once as `exact`, again as a no-op `relink`) whenever the exact
    match was already correct.
    """
    chains, predecessor_ids = await _accepted_chains(session)
    if not chains:
        return []
    overrides = old_overrides or {}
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
                )
            )
        )
    ).all()

    session_cache: dict[date, date | None] = {}
    bar_cache: dict[tuple[int, date], bool] = {}
    out: list[Relink] = []
    for action_id, old_instrument_id, isin, symbol, ex_date, kind in candidates:
        if action_id in skip_action_ids:
            continue
        effective_old = overrides.get(action_id, old_instrument_id)
        matches = [c for c in chains if action_matches_chain(isin, symbol, c.isins, c.symbols)]
        if len(matches) != 1:
            continue
        before = await _previous_session(session, ex_date, session_cache)
        if before is None:
            continue
        qualifying = [
            m for m in matches[0].members if await _has_bar(session, m, before, bar_cache)
        ]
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


def _post_go_live(relinks: list[Relink]) -> list[Relink]:
    return sorted((r for r in relinks if r.ex_date >= GO_LIVE_DATE), key=lambda r: r.ex_date)


async def plan_link(session: AsyncSession) -> LinkReport:
    """Read-only preview of what `link_instruments` would do.

    For `successions.run_successions`'s dry run: it never writes, so it is
    safe inside `SET TRANSACTION READ ONLY`, unlike `link_instruments` itself.

    An exact ISIN match to a *predecessor* is not excluded from pass 2's
    preview -- the predecessor can never trade again (S-C), so the real
    sequential run would reconsider it too, and might improve it to the
    live member. Only a match to something else (a live or unrelated
    instrument) is frozen, matching pass 1's "never re-pointed" guarantee.
    """
    _, predecessor_ids = await _accepted_chains(session)
    exact = await _exact_candidates(session)
    frozen = frozenset(aid for aid, target in exact.items() if target not in predecessor_ids)
    overrides = {aid: target for aid, target in exact.items() if aid not in frozen}
    relinks = await _relink_candidates(session, skip_action_ids=frozen, old_overrides=overrides)
    total_unlinked = (
        await session.scalar(
            select(func.count())
            .select_from(CorporateAction)
            .where(CorporateAction.instrument_id.is_(None))
        )
    ) or 0
    resolved_from_unlinked = len(exact) + sum(1 for r in relinks if r.old_instrument_id is None)
    return LinkReport(
        exact=len(exact),
        relinked=len(relinks),
        still_unlinked=total_unlinked - resolved_from_unlinked,
        post_go_live=_post_go_live(relinks),
    )


def _optional_date(value: object) -> date | None:
    text = str(value or "").strip()
    if text in ("", "-"):
        return None
    try:
        return parse_nse_date(text)
    except ParseError:
        return None


class CorporateActionsService:
    def __init__(self, session: AsyncSession, clock: Clock) -> None:
        self._db = session
        self._clock = clock

    async def upsert_from_nse(self, records: Sequence[Mapping[str, Any]]) -> int:
        now = self._clock.now()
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
        if not values:
            return 0
        # NSE returns one record per (symbol, series); a company listed in both
        # EQ and BE yields duplicate (isin, ex_date, subject) rows that would
        # otherwise trip Postgres's cardinality_violation for a multi-row
        # ON CONFLICT hitting the same target twice. Keep the last occurrence.
        deduped: dict[tuple[str, date, str], dict[str, Any]] = {}
        for value in values:
            deduped[(value["isin"], value["ex_date"], value["subject"])] = value
        values = list(deduped.values())
        known = await InstrumentsService(self._db, self._clock).by_isins(
            {v["isin"] for v in values}
        )
        for value in values:
            inst = known.get(value["isin"])
            value["instrument_id"] = inst.id if inst else None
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
        stmt = stmt.on_conflict_do_update(
            constraint="uq_corporate_actions_isin_ex_subject",
            set_={
                "instrument_id": stmt.excluded.instrument_id,
                "symbol": stmt.excluded.symbol,
                "record_date": stmt.excluded.record_date,
                "kind": stmt.excluded.kind,
                "price_factor": stmt.excluded.price_factor,
                "dividend_amount": stmt.excluded.dividend_amount,
            },
        )
        await self._db.execute(stmt)
        return len(values)

    async def link_instruments(self) -> LinkReport:
        """Pass 1: exact ISIN match, unchanged. Pass 2: follows accepted successions (S-C).

        Pass 2 only reconsiders a row that is unlinked, or linked to the
        predecessor of an accepted succession -- never a row pass 1 just
        linked exactly, and never a fresh symbol match outside the accepted
        table. It never touches `applied_at`.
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
        relinks = await _relink_candidates(self._db)
        for relink in relinks:
            await self._db.execute(
                update(CorporateAction)
                .where(CorporateAction.id == relink.action_id)
                .values(instrument_id=relink.new_instrument_id)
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
        )

    async def price_factors(self, instrument_id: int) -> list[tuple[date, Decimal]]:
        rows = await self._db.execute(
            select(CorporateAction.ex_date, CorporateAction.price_factor)
            .where(
                CorporateAction.instrument_id == instrument_id,
                CorporateAction.kind.in_([ActionKind.SPLIT.value, ActionKind.BONUS.value]),
                CorporateAction.price_factor.is_not(None),
            )
            .order_by(CorporateAction.ex_date)
        )
        return [(ex_date, factor) for ex_date, factor in rows.tuples() if factor is not None]

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind, parse_subject
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.parsers import ParseError, parse_nse_date
from paperbull.platform.clock import Clock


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

    async def link_instruments(self) -> int:
        result = cast(
            "CursorResult[Any]",
            await self._db.execute(
                update(CorporateAction)
                .where(
                    CorporateAction.instrument_id.is_(None), CorporateAction.isin == Instrument.isin
                )
                .values(instrument_id=Instrument.id)
            ),
        )
        return result.rowcount or 0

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

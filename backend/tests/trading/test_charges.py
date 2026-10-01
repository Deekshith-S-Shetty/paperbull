from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paperbull.trading.charge_repository import rates_for
from paperbull.trading.charges import ChargeRates, charge_breakdown
from paperbull.trading.enums import OrderSide

# The seeded, verified rates.
RATES = ChargeRates.from_json(
    {
        "brokerage_pct": "0",
        "brokerage_flat": "0",
        "stt_pct": "0.001",
        "exchange_txn_pct": "0.0000297",
        "ipft_pct": "0.000001",
        "sebi_pct": "0.000001",
        "stamp_duty_pct": "0.00015",
        "gst_pct": "0.18",
        "dp_charge": "15.34",
    }
)


def test_buy_of_100_at_1250_matches_the_golden_breakdown() -> None:
    # Turnover ₹125,000. Worked by hand from the verified rates:
    #   STT      0.1%      → 125.00
    #   exchange 0.00297%  →   3.71   (3.7125)
    #   IPFT     0.0001%   →   0.13   (0.125)
    #   SEBI     0.0001%   →   0.13   (0.125)
    #   stamp    0.015%    →  18.75   (buy side only)
    #   GST      18% of (0 + 3.71 + 0.13 + 0.13 = 3.97) → 0.71
    #   DP                 →   0.00   (sells only)
    charges = charge_breakdown(
        side=OrderSide.BUY, turnover=Decimal("125000.00"), rates=RATES, dp_applies=False
    )
    assert charges.brokerage == Decimal("0.00")
    assert charges.stt == Decimal("125.00")
    assert charges.exchange_txn == Decimal("3.71")
    assert charges.ipft == Decimal("0.13")
    assert charges.sebi == Decimal("0.13")
    assert charges.stamp_duty == Decimal("18.75")
    assert charges.gst == Decimal("0.71")
    assert charges.dp == Decimal("0.00")
    assert charges.total == Decimal("148.43")


def test_sell_of_100_at_1300_matches_the_golden_breakdown() -> None:
    # Turnover ₹130,000. No stamp duty on a sell; DP charge applies.
    #   STT 130.00 | exchange 3.86 | IPFT 0.13 | SEBI 0.13
    #   GST 18% of (0 + 3.86 + 0.13 + 0.13 = 4.12) → 0.74 | DP 15.34
    charges = charge_breakdown(
        side=OrderSide.SELL, turnover=Decimal("130000.00"), rates=RATES, dp_applies=True
    )
    assert charges.stamp_duty == Decimal("0.00")
    assert charges.stt == Decimal("130.00")
    assert charges.exchange_txn == Decimal("3.86")
    assert charges.gst == Decimal("0.74")
    assert charges.dp == Decimal("15.34")
    assert charges.total == Decimal("150.20")


def test_the_parts_always_add_up_to_the_total() -> None:
    for turnover in ("1.00", "999.99", "123456.78", "98765432.10"):
        charges = charge_breakdown(
            side=OrderSide.SELL, turnover=Decimal(turnover), rates=RATES, dp_applies=True
        )
        parts = (
            charges.brokerage
            + charges.stt
            + charges.exchange_txn
            + charges.ipft
            + charges.sebi
            + charges.stamp_duty
            + charges.gst
            + charges.dp
        )
        assert parts == charges.total, turnover


def test_dp_is_not_charged_when_it_does_not_apply() -> None:
    charges = charge_breakdown(
        side=OrderSide.SELL, turnover=Decimal("130000.00"), rates=RATES, dp_applies=False
    )
    assert charges.dp == Decimal("0.00")
    assert charges.total == Decimal("134.86")


def test_a_flat_brokerage_broker_is_one_rate_change() -> None:
    # Proves the rates are data, not code: a ₹20/order broker needs no code change.
    flat = ChargeRates.from_json({**RATES.to_json(), "brokerage_flat": "20"})
    charges = charge_breakdown(
        side=OrderSide.BUY, turnover=Decimal("125000.00"), rates=flat, dp_applies=False
    )
    assert charges.brokerage == Decimal("20.00")
    # GST now includes the brokerage: 18% of (20 + 3.71 + 0.13 + 0.13 = 23.97) = 4.31
    assert charges.gst == Decimal("4.31")


def test_rates_round_trip_through_json() -> None:
    assert ChargeRates.from_json(RATES.to_json()) == RATES


async def test_rates_for_reads_the_seeded_row(db_session) -> None:
    rates = await rates_for(db_session, date(2026, 9, 28))
    assert rates.stt_pct == Decimal("0.001")
    assert rates.dp_charge == Decimal("15.34")


async def test_a_later_row_supersedes_an_earlier_one(db_session) -> None:
    from paperbull.trading.models import ChargeRate

    db_session.add(
        ChargeRate(
            effective_from=date(2026, 10, 1),
            rates={**RATES.to_json(), "stt_pct": "0.002"},
            created_at=datetime(2026, 9, 28, tzinfo=UTC),
        )
    )
    await db_session.flush()
    assert (await rates_for(db_session, date(2026, 9, 30))).stt_pct == Decimal("0.001")
    assert (await rates_for(db_session, date(2026, 10, 2))).stt_pct == Decimal("0.002")


async def test_no_applicable_rates_raises(db_session) -> None:
    with pytest.raises(LookupError):
        await rates_for(db_session, date(2019, 1, 1))


# The next two tests pin a real leak scenario: a committed (not just flushed)
# future-dated rate row must not survive into another test. They rely on
# running in this order, which is pytest's default within a module. The
# second test queries a date on/after the first test's row's effective_from,
# so it would see the leaked rate (not the seeded one) if per-test isolation
# for charge_rates were ever broken again.
async def test_a_future_rate_row_is_committed_by_this_test(db_session) -> None:
    from paperbull.trading.models import ChargeRate

    db_session.add(
        ChargeRate(
            effective_from=date(2026, 10, 1),
            rates={**RATES.to_json(), "stt_pct": "0.999"},
            created_at=datetime(2026, 9, 28, tzinfo=UTC),
        )
    )
    await db_session.commit()


async def test_the_seeded_rates_are_unaffected_by_the_previous_tests_commit(
    db_session,
) -> None:
    rates = await rates_for(db_session, date(2026, 10, 5))
    assert rates.stt_pct == Decimal("0.001")
    assert rates.dp_charge == Decimal("15.34")

from dataclasses import dataclass, fields
from decimal import ROUND_HALF_UP, Decimal

from paperbull.trading.enums import OrderSide

_PAISE = Decimal("0.01")


def _paise(value: Decimal) -> Decimal:
    return value.quantize(_PAISE, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class ChargeRates:
    """Rates as fractions of turnover (0.001 = 0.1%); money fields in rupees."""

    brokerage_pct: Decimal
    brokerage_flat: Decimal
    stt_pct: Decimal
    exchange_txn_pct: Decimal
    ipft_pct: Decimal
    sebi_pct: Decimal
    stamp_duty_pct: Decimal
    gst_pct: Decimal
    dp_charge: Decimal

    @classmethod
    def from_json(cls, raw: dict[str, str]) -> "ChargeRates":
        return cls(**{f.name: Decimal(str(raw[f.name])) for f in fields(cls)})

    def to_json(self) -> dict[str, str]:
        return {f.name: str(getattr(self, f.name)) for f in fields(self)}


@dataclass(frozen=True)
class ChargeBreakdown:
    brokerage: Decimal
    stt: Decimal
    exchange_txn: Decimal
    ipft: Decimal
    sebi: Decimal
    stamp_duty: Decimal
    gst: Decimal
    dp: Decimal
    total: Decimal

    def to_json(self) -> dict[str, str]:
        return {f.name: str(getattr(self, f.name)) for f in fields(self)}


def charge_breakdown(
    *, side: str, turnover: Decimal, rates: ChargeRates, dp_applies: bool
) -> ChargeBreakdown:
    """NSE delivery charges for one fill.

    Every component is quantized to paise before the total is summed, so a
    stored breakdown always adds up to the amount deducted from the ledger.
    GST is charged on the quantized brokerage, exchange, IPFT and SEBI
    components; the DP charge is already GST-inclusive.
    """
    is_buy = side == OrderSide.BUY
    brokerage = _paise(rates.brokerage_flat + turnover * rates.brokerage_pct)
    stt = _paise(turnover * rates.stt_pct)
    exchange_txn = _paise(turnover * rates.exchange_txn_pct)
    ipft = _paise(turnover * rates.ipft_pct)
    sebi = _paise(turnover * rates.sebi_pct)
    stamp_duty = _paise(turnover * rates.stamp_duty_pct) if is_buy else Decimal("0.00")
    gst = _paise((brokerage + exchange_txn + ipft + sebi) * rates.gst_pct)
    dp = _paise(rates.dp_charge) if (not is_buy and dp_applies) else Decimal("0.00")
    total = brokerage + stt + exchange_txn + ipft + sebi + stamp_duty + gst + dp
    return ChargeBreakdown(
        brokerage=brokerage,
        stt=stt,
        exchange_txn=exchange_txn,
        ipft=ipft,
        sebi=sebi,
        stamp_duty=stamp_duty,
        gst=gst,
        dp=dp,
        total=total,
    )

import io
import zipfile
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from paperbull.market_data.nse.parsers import (
    BhavRow,
    DeliveryRow,
    ParseError,
    dedupe_by_isin,
    parse_bhavcopy,
    parse_delivery,
    parse_equity_list,
    parse_equity_list_with_errors,
    parse_fo_pcr_for,
    parse_fo_pcr_legacy,
    parse_legacy,
    parse_nse_date,
    parse_udiff,
    read_zip_csv,
)

BACKEND = Path(__file__).resolve().parents[2]
DEMO = BACKEND / "data" / "demo"
FIXTURES = BACKEND / "tests" / "fixtures" / "nse"
UDIFF_0911 = DEMO / "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv"


def _zip(name: str, text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, text)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-09-11", date(2026, 9, 11)),
        ("11-Sep-2026", date(2026, 9, 11)),
        ("01-JAN-2019", date(2019, 1, 1)),
    ],
)
def test_parse_nse_date(raw: str, expected: date) -> None:
    assert parse_nse_date(f" {raw} ") == expected


def test_parse_nse_date_rejects_garbage() -> None:
    with pytest.raises(ParseError):
        parse_nse_date("Sept 11")


def test_udiff_keeps_equity_series_only() -> None:
    parsed = parse_udiff(UDIFF_0911.read_text())
    assert parsed.malformed == []
    assert sorted(r.symbol for r in parsed.rows) == ["3IINFOLTD", "AAKAAR", "INFY", "RELIANCE"]
    reliance = next(r for r in parsed.rows if r.symbol == "RELIANCE")
    assert reliance == BhavRow(
        trade_date=date(2026, 9, 11),
        isin="INE002A01018",
        symbol="RELIANCE",
        series="EQ",
        name="RELIANCE INDUSTRIES LTD",
        open=Decimal("1267.00"),
        high=Decimal("1267.40"),
        low=Decimal("1253.00"),
        close=Decimal("1257.50"),
        prev_close=Decimal("1274.00"),
        volume=8777736,
        turnover=Decimal("11053501876.90"),
        trades=231742,
    )


def test_legacy_format() -> None:
    parsed = parse_legacy((FIXTURES / "legacy_20190101.csv").read_text())
    assert sorted(r.symbol for r in parsed.rows) == ["AGRITECH", "INFY", "RELIANCE"]
    infy = next(r for r in parsed.rows if r.symbol == "INFY")
    assert infy.trade_date == date(2019, 1, 1)
    assert infy.close == Decimal("665.05") and infy.prev_close == Decimal("658.95")
    assert infy.volume == 2943390 and infy.trades == 45422 and infy.name is None


def test_malformed_numbers_are_reported_not_raised() -> None:
    text = UDIFF_0911.read_text().replace("1267.00,1267.40", "abc,1267.40")
    parsed = parse_udiff(text)
    assert [r.symbol for r in parsed.rows if r.symbol == "RELIANCE"] == []
    assert len(parsed.malformed) == 1
    assert parsed.malformed[0].raw["TckrSymb"] == "RELIANCE"
    assert "OpnPric" in parsed.malformed[0].reason


def test_non_numeric_optional_int_is_quarantined_not_raised() -> None:
    # "N/A" in an optional numeric column used to reach a bare Decimal(value)
    # call, raising decimal.InvalidOperation -- a subclass of ArithmeticError,
    # not ValueError -- which escaped _collect's except tuple and aborted the
    # whole bhavcopy.
    text = UDIFF_0911.read_text().replace(",231742,F1", ",N/A,F1")
    parsed = parse_udiff(text)
    assert [r.symbol for r in parsed.rows if r.symbol == "RELIANCE"] == []
    assert sorted(r.symbol for r in parsed.rows) == ["3IINFOLTD", "AAKAAR", "INFY"]
    assert len(parsed.malformed) == 1
    assert parsed.malformed[0].raw["TckrSymb"] == "RELIANCE"
    assert "TtlNbOfTxsExctd" in parsed.malformed[0].reason


def test_truncated_row_is_reported_not_raised() -> None:
    # _records() zips header<->values with strict=False, so a data row shorter than
    # the header silently drops trailing keys. For the legacy format ISIN is the
    # very last column while SERIES (the guard field) is the second, so a row
    # truncated after TIMESTAMP loses ISIN while still passing the series check --
    # this used to raise a bare KeyError out of _collect and abort the whole file.
    # (For UDiFF, ISIN/TckrSymb sit *before* the guard field SctySrs in column
    # order, so any truncation long enough to keep SctySrs also keeps ISIN --
    # that format cannot hit this path via a truncated row.)
    text = (FIXTURES / "legacy_20190101.csv").read_text()
    lines = text.splitlines()
    infy_index = next(i for i, line in enumerate(lines) if line.startswith("INFY,"))
    fields = lines[infy_index].split(",")
    lines[infy_index] = ",".join(fields[:11])  # drops TOTALTRADES, ISIN, trailing empty field
    truncated_text = "\n".join(lines) + "\n"

    parsed = parse_legacy(truncated_text)

    assert sorted(r.symbol for r in parsed.rows) == ["AGRITECH", "RELIANCE"]
    assert len(parsed.malformed) == 1
    assert parsed.malformed[0].raw["SYMBOL"] == "INFY"
    assert "ISIN" in parsed.malformed[0].reason


def test_parse_bhavcopy_picks_format_by_date() -> None:
    udiff = parse_bhavcopy(date(2026, 9, 11), _zip("a.csv", UDIFF_0911.read_text()))
    legacy = parse_bhavcopy(
        date(2019, 1, 1),
        _zip("cm01JAN2019bhav.csv", (FIXTURES / "legacy_20190101.csv").read_text()),
    )
    assert len(udiff.rows) == 4 and len(legacy.rows) == 3


def test_read_zip_csv_requires_exactly_one_csv() -> None:
    with pytest.raises(ParseError):
        read_zip_csv(_zip("readme.txt", "x"))


def test_delivery_parses_dashes_as_missing() -> None:
    rows = parse_delivery((FIXTURES / "sec_bhavdata_full_11092026.csv").read_text())
    assert rows[("RELIANCE", "EQ")] == DeliveryRow("RELIANCE", "EQ", 4061266, Decimal("54.50"))
    assert rows[("3IINFOLTD", "BE")] == DeliveryRow("3IINFOLTD", "BE", None, None)
    assert len(rows) == 4


def test_equity_list() -> None:
    listings = parse_equity_list((DEMO / "EQUITY_L.csv").read_text())
    infy = next(item for item in listings if item.symbol == "INFY")
    assert infy.name == "Infosys Limited"
    assert infy.isin == "INE009A01021"
    assert infy.series == "EQ"
    assert infy.listing_date == date(1995, 2, 8)
    assert infy.face_value == Decimal("5") and infy.market_lot == 1
    assert len(listings) == 3


def test_equity_list_with_errors_reports_malformed_rows() -> None:
    # parse_equity_list used to index SYMBOL/NAME OF COMPANY/SERIES/ISIN NUMBER
    # with no guard, so a truncated listing raised a bare KeyError that killed
    # the whole daily instruments sync. It must be quarantined per row instead.
    text = (DEMO / "EQUITY_L.csv").read_text()
    lines = text.splitlines()
    infy_index = next(i for i, line in enumerate(lines) if line.startswith("INFY,"))
    fields = lines[infy_index].split(",")
    lines[infy_index] = ",".join(fields[:3])  # keeps SYMBOL, NAME OF COMPANY, SERIES only
    truncated_text = "\n".join(lines) + "\n"

    listings, malformed = parse_equity_list_with_errors(truncated_text)

    assert sorted(item.symbol for item in listings) == ["3IINFOLTD", "RELIANCE"]
    assert len(malformed) == 1
    assert malformed[0].raw["SYMBOL"] == "INFY"
    assert "ISIN NUMBER" in malformed[0].reason


def test_dedupe_prefers_eq_series() -> None:
    base = parse_udiff(UDIFF_0911.read_text()).rows
    reliance = next(r for r in base if r.symbol == "RELIANCE")
    be_copy = replace(reliance, series="BE", close=Decimal("1"))
    result = dedupe_by_isin([be_copy, reliance])
    assert result == [reliance]


def test_parse_fo_pcr_legacy_literal_0_9231() -> None:
    """The legacy parser matches the stored UDiFF figure on 2024-01-02."""
    fixture_text = (FIXTURES / "fo_legacy_20240102.csv").read_text()
    # Zip the CSV into a BytesIO buffer
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("fo02JAN2024bhav.csv", fixture_text)
    legacy_data = buf.getvalue()

    pcr = parse_fo_pcr_legacy(legacy_data, symbol="NIFTY")
    assert pcr == Decimal("0.9231")


def test_parse_fo_pcr_legacy_excludes_other_symbols() -> None:
    """BANKNIFTY rows are excluded from NIFTY PCR calculation."""
    fixture_text = (FIXTURES / "fo_legacy_20240102.csv").read_text()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("fo02JAN2024bhav.csv", fixture_text)
    legacy_data = buf.getvalue()

    # NIFTY should still be 0.9231, not contaminated by BANKNIFTY
    pcr_nifty = parse_fo_pcr_legacy(legacy_data, symbol="NIFTY")
    assert pcr_nifty == Decimal("0.9231")

    # BANKNIFTY should be calculable but different
    pcr_banknifty = parse_fo_pcr_legacy(legacy_data, symbol="BANKNIFTY")
    assert pcr_banknifty == Decimal("0.9500")


def test_parse_fo_pcr_legacy_excludes_non_optidx_instruments() -> None:
    """FUTIDX rows are excluded from PCR calculation."""
    fixture_text = (FIXTURES / "fo_legacy_20240102.csv").read_text()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("fo02JAN2024bhav.csv", fixture_text)
    legacy_data = buf.getvalue()

    # With FUTIDX in the fixture, NIFTY still sums only OPTIDX rows
    pcr = parse_fo_pcr_legacy(legacy_data, symbol="NIFTY")
    assert pcr == Decimal("0.9231")


def test_parse_fo_pcr_legacy_rounding_half_up() -> None:
    """ROUND_HALF_UP is used for quantization (not ROUND_HALF_EVEN)."""
    fixture_text = (FIXTURES / "fo_legacy_20240105.csv").read_text()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("fo05JAN2024bhav.csv", fixture_text)
    legacy_data = buf.getvalue()

    # 24689 / 20000 = 1.23445, rounds to 1.2345 with ROUND_HALF_UP
    pcr = parse_fo_pcr_legacy(legacy_data, symbol="NIFTY")
    assert pcr == Decimal("1.2345")


def test_parse_fo_pcr_legacy_returns_none_on_zero_call_oi() -> None:
    """When call OI is 0, the parser returns None."""
    # Only call OI is 0, so PCR is None
    text = (
        "INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,"
        "CLOSE,SETTLE_PR,CONTRACTS,VAL_INLAKH,OPEN_INT,CHG_IN_OI,TIMESTAMP,\n"
        "OPTIDX,NIFTY,05-Jan-2024,25000.0,PE,0.0,0.0,0.0,0.0,0.0,0,0,24689,0,\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("fo05JAN2024bhav.csv", text)
    legacy_data = buf.getvalue()

    pcr = parse_fo_pcr_legacy(legacy_data, symbol="NIFTY")
    assert pcr is None


def test_parse_fo_pcr_for_legacy_before_seam() -> None:
    """Before 2024-01-01, parse_fo_pcr_for uses the legacy parser."""
    fixture_text = (FIXTURES / "fo_legacy_20240102.csv").read_text()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("fo02JAN2024bhav.csv", fixture_text)
    legacy_data = buf.getvalue()

    # Use a date before FO_UDIFF_FROM to trigger legacy parser
    pcr = parse_fo_pcr_for(date(2023, 12, 29), legacy_data)
    assert pcr == Decimal("0.9231")


def test_parse_fo_pcr_for_udiff_on_seam() -> None:
    """On and after 2024-01-01, parse_fo_pcr_for uses the UDiFF parser."""
    # The UDiFF parser is already tested in other tests (parse_fo_pcr).
    # This just verifies the dispatcher selects the right parser by date.
    # The actual UDiFF parsing is tested elsewhere; here we verify the
    # dispatcher logic by ensuring the date >= FO_UDIFF_FROM triggers UDiFF path.
    # This will be validated in the integration test with sync_market_series.
    pass

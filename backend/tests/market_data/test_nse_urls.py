from datetime import date

import pytest

from paperbull.market_data.nse.urls import (
    FO_UDIFF_FROM,
    bhavcopy_url,
    corporate_actions_url,
    delivery_url,
    fo_bhavcopy_legacy_url,
    fo_bhavcopy_url,
    fo_bhavcopy_url_for,
    uses_udiff,
)


def test_udiff_url_from_cutover() -> None:
    assert uses_udiff(date(2024, 7, 8))
    assert bhavcopy_url(date(2026, 9, 11)) == (
        "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv.zip"
    )


def test_legacy_url_before_cutover_uses_uppercase_month() -> None:
    assert not uses_udiff(date(2024, 7, 5))
    assert bhavcopy_url(date(2019, 1, 1)) == (
        "https://nsearchives.nseindia.com/content/historical/EQUITIES/2019/JAN/cm01JAN2019bhav.csv.zip"
    )
    assert bhavcopy_url(date(2016, 9, 15)).endswith("/2016/SEP/cm15SEP2016bhav.csv.zip")


def test_delivery_url() -> None:
    assert delivery_url(date(2026, 9, 11)) == (
        "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_11092026.csv"
    )


def test_corporate_actions_url() -> None:
    assert corporate_actions_url(date(2026, 8, 1), date(2026, 9, 15)) == (
        "https://www.nseindia.com/api/corporates-corporateActions"
        "?index=equities&from_date=01-08-2026&to_date=15-09-2026"
    )


def test_corporate_actions_url_names_the_etf_and_sme_feeds() -> None:
    assert corporate_actions_url(date(2019, 12, 1), date(2019, 12, 31), "mf") == (
        "https://www.nseindia.com/api/corporates-corporateActions"
        "?index=mf&from_date=01-12-2019&to_date=31-12-2019"
    )
    assert corporate_actions_url(date(2023, 1, 1), date(2023, 1, 31), "sme") == (
        "https://www.nseindia.com/api/corporates-corporateActions"
        "?index=sme&from_date=01-01-2023&to_date=31-01-2023"
    )


def test_corporate_actions_url_refuses_an_unknown_feed() -> None:
    with pytest.raises(ValueError, match="unknown corporate-actions index 'etf'"):
        corporate_actions_url(date(2019, 12, 1), date(2019, 12, 31), "etf")


def test_fo_bhavcopy_legacy_url() -> None:
    assert fo_bhavcopy_legacy_url(date(2024, 1, 2)) == (
        "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/2024/JAN/fo02JAN2024bhav.csv.zip"
    )
    assert fo_bhavcopy_legacy_url(date(2023, 12, 29)) == (
        "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/2023/DEC/fo29DEC2023bhav.csv.zip"
    )


def test_fo_bhavcopy_url_udiff() -> None:
    assert fo_bhavcopy_url(date(2024, 1, 1)) == (
        "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20240101_F_0000.csv.zip"
    )


def test_fo_udiff_from_constant() -> None:
    assert date(2024, 1, 1) == FO_UDIFF_FROM


def test_fo_bhavcopy_url_for_legacy_before_seam() -> None:
    assert fo_bhavcopy_url_for(date(2023, 12, 29)) == (
        "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/2023/DEC/fo29DEC2023bhav.csv.zip"
    )


def test_fo_bhavcopy_url_for_udiff_on_seam() -> None:
    assert fo_bhavcopy_url_for(date(2024, 1, 1)) == (
        "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20240101_F_0000.csv.zip"
    )


def test_fo_bhavcopy_url_for_udiff_after_seam() -> None:
    assert fo_bhavcopy_url_for(date(2024, 1, 2)) == (
        "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20240102_F_0000.csv.zip"
    )

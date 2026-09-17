from datetime import date

from paperbull.market_data.nse.urls import (
    bhavcopy_url,
    corporate_actions_url,
    delivery_url,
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

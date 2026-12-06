from datetime import date

ARCHIVES = "https://nsearchives.nseindia.com"
WWW = "https://www.nseindia.com"
UDIFF_CUTOVER = date(2024, 7, 8)
FO_UDIFF_FROM = date(2024, 1, 1)
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

EQUITY_LIST_URL = f"{ARCHIVES}/content/equities/EQUITY_L.csv"
HOLIDAY_MASTER_URL = f"{WWW}/api/holiday-master?type=trading"


def uses_udiff(day: date) -> bool:
    return day >= UDIFF_CUTOVER


def bhavcopy_url(day: date) -> str:
    if uses_udiff(day):
        return f"{ARCHIVES}/content/cm/BhavCopy_NSE_CM_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"
    mon = _MONTHS[day.month - 1]
    return (
        f"{ARCHIVES}/content/historical/EQUITIES/{day.year}/{mon}/"
        f"cm{day.day:02d}{mon}{day.year}bhav.csv.zip"
    )


def delivery_url(day: date) -> str:
    return f"{ARCHIVES}/products/content/sec_bhavdata_full_{day:%d%m%Y}.csv"


#: NSE's corporate-action feeds. `equities` is the main board; `mf` holds the
#: ETF unit splits (NIFTYBEES 10:1, GOLDBEES 100:1, ex 2019-12-19) and `sme`
#: the SME board's splits and bonuses. Each accepts a date range (probed
#: 2026-12-06: `mf` 2017 returned 2,218 records, `sme` Jan 2023 returned 6).
#: ISIN-successions Task 3b.
ACTION_INDICES = ("equities", "mf", "sme")
EXTENDED_ACTION_INDICES = ("mf", "sme")


def corporate_actions_url(start: date, end: date, index: str = "equities") -> str:
    if index not in ACTION_INDICES:
        raise ValueError(f"unknown corporate-actions index {index!r}")
    return (
        f"{WWW}/api/corporates-corporateActions"
        f"?index={index}&from_date={start:%d-%m-%Y}&to_date={end:%d-%m-%Y}"
    )


FII_DII_URL = f"{WWW}/api/fiidiiTradeReact"


def index_close_url(day: date) -> str:
    return f"{ARCHIVES}/content/indices/ind_close_all_{day:%d%m%Y}.csv"


def fo_bhavcopy_url(day: date) -> str:
    return f"{ARCHIVES}/content/fo/BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"


def fo_bhavcopy_legacy_url(day: date) -> str:
    """Legacy F&O bhavcopy URL for days before the UDiFF cutover.

    Format: https://nsearchives.nseindia.com/content/historical/DERIVATIVES/{YYYY}/{MON}/fo{DD}{MON}{YYYY}bhav.csv.zip
    Example: fo02JAN2024bhav.csv.zip for 2024-01-02
    """
    mon = _MONTHS[day.month - 1]
    return (
        f"{ARCHIVES}/content/historical/DERIVATIVES/{day.year}/{mon}/"
        f"fo{day.day:02d}{mon}{day.year}bhav.csv.zip"
    )


def fo_bhavcopy_url_for(day: date) -> str:
    """F&O bhavcopy URL dispatcher: legacy before FO_UDIFF_FROM, UDiFF after."""
    if day < FO_UDIFF_FROM:
        return fo_bhavcopy_legacy_url(day)
    return fo_bhavcopy_url(day)

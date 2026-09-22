from datetime import date

ARCHIVES = "https://nsearchives.nseindia.com"
WWW = "https://www.nseindia.com"
UDIFF_CUTOVER = date(2024, 7, 8)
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


def corporate_actions_url(start: date, end: date) -> str:
    return (
        f"{WWW}/api/corporates-corporateActions"
        f"?index=equities&from_date={start:%d-%m-%Y}&to_date={end:%d-%m-%Y}"
    )


FII_DII_URL = f"{WWW}/api/fiidiiTradeReact"


def index_close_url(day: date) -> str:
    return f"{ARCHIVES}/content/indices/ind_close_all_{day:%d%m%Y}.csv"


def fo_bhavcopy_url(day: date) -> str:
    return f"{ARCHIVES}/content/fo/BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"

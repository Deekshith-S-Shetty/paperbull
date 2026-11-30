import re

_SLUG = re.compile(r"[^a-z0-9]+")


def index_key(name: str) -> str:
    return "index:" + _SLUG.sub("_", name.strip().lower()).strip("_")


NIFTY_50 = index_key("Nifty 50")
NIFTY_BANK = index_key("Nifty Bank")
NIFTY_NEXT_50 = index_key("Nifty Next 50")
NIFTY_500 = index_key("Nifty 500")
NIFTY_MIDCAP_150 = index_key("Nifty Midcap 150")
NIFTY_SMALLCAP_250 = index_key("Nifty Smallcap 250")

INDIA_VIX = "india_vix"
PCR_NIFTY = "pcr:nifty"
FII_NET = "flow:fii_net"
DII_NET = "flow:dii_net"

SP500 = "global:sp500"
NASDAQ = "global:nasdaq"
USDINR = "global:usdinr"
BRENT = "global:brent"
UST10Y = "global:ust10y"

BREADTH_ADV_FRAC = "breadth:adv_frac"
BREADTH_ABOVE_50 = "breadth:above_50dma"
BREADTH_ABOVE_200 = "breadth:above_200dma"
BREADTH_NH_NL = "breadth:nh_nl"

# Index names exactly as they appear in ind_close_all_DDMMYYYY.csv.
TRACKED_INDICES: dict[str, str] = {
    "Nifty 50": NIFTY_50,
    "Nifty Bank": NIFTY_BANK,
    "Nifty Next 50": NIFTY_NEXT_50,
    "Nifty 500": NIFTY_500,
    "Nifty Midcap 150": NIFTY_MIDCAP_150,
    "Nifty Smallcap 250": NIFTY_SMALLCAP_250,
    "India VIX": INDIA_VIX,
}

GLOBAL_TICKERS: dict[str, str] = {
    "^GSPC": SP500,
    "^IXIC": NASDAQ,
    "INR=X": USDINR,
    "BZ=F": BRENT,
    "^TNX": UST10Y,
}

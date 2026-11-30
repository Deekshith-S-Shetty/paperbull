"""The closed registry of the mood score's 17 components (Ruling R-G).

**Closed, deliberately.** §6.2 names macro news sentiment as "from M5
onward" (Ruling R-E) and sector mood as M4's (Ruling R-F); neither is a
component here. Adding an eighteenth later is a new method -- a full
refit, not an append -- which is exactly why this tuple is asserted whole
in `tests/sentiment/test_components.py`, not by count: a count would not
notice a dropped or substituted key, only a changed *size*.

`key` is the string `features.assemble()` uses to key its output dict, and
`label` is the human text the API sends -- the frontend carries no label
table of its own, so this is the one place a component's name is spelled.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Component:
    key: str
    label: str


COMPONENTS: tuple[Component, ...] = (
    Component("vix_level", "India VIX level"),
    Component("vix_5d", "India VIX, 5-session change"),
    Component("fii_1d", "FII net flow"),
    Component("dii_1d", "DII net flow"),
    Component("fii_5d", "FII net flow, 5-session sum"),
    Component("dii_5d", "DII net flow, 5-session sum"),
    Component("ad_fraction", "Market breadth: advance/decline"),
    Component("above_50dma", "Breadth above the 50-day average"),
    Component("above_200dma", "Breadth above the 200-day average"),
    Component("nh_nl", "New highs minus new lows"),
    Component("pcr", "Nifty put-call ratio"),
    Component("nifty_vs_200dma", "Nifty 50 vs its 200-day average"),
    Component("sp500_1d", "S&P 500, latest session"),
    Component("nasdaq_1d", "Nasdaq, latest session"),
    Component("usdinr_5d", "USD/INR, 5-session change"),
    Component("brent_5d", "Brent crude, 5-session change"),
    Component("ust10y_5d", "US 10-year yield, 5-session change"),
)

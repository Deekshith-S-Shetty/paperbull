from datetime import date

from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.parsers import ParsedBhavcopy, parse_bhavcopy
from paperbull.market_data.nse.urls import bhavcopy_url


class NseBhavcopySource:
    name = "nse_bhavcopy"

    def __init__(self, http: NseHttp) -> None:
        self._http = http

    async def daily_candles(self, day: date) -> ParsedBhavcopy:
        return parse_bhavcopy(day, await self._http.get_bytes(bhavcopy_url(day), cache=True))

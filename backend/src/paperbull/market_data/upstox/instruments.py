import gzip
import json
from dataclasses import dataclass
from typing import Any

UPSTOX_NSE_INSTRUMENTS_URL = (
    "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
)


@dataclass(frozen=True)
class UpstoxInstrument:
    isin: str
    instrument_key: str
    trading_symbol: str
    name: str
    short_name: str | None
    tick_size_paise: int
    lot_size: int | None
    exchange_token: str | None


@dataclass(frozen=True)
class UpstoxUniverse:
    equities: dict[str, UpstoxInstrument]
    indices: dict[str, str]


def parse_instruments(gzipped: bytes) -> UpstoxUniverse:
    rows: list[dict[str, Any]] = json.loads(gzip.decompress(gzipped))
    equities: dict[str, UpstoxInstrument] = {}
    indices: dict[str, str] = {}
    for row in rows:
        segment = row.get("segment")
        try:
            if segment == "NSE_EQ" and row.get("instrument_type") == "EQ":
                isin = str(row.get("isin") or "")
                if not isin:
                    continue
                trading_symbol = row["trading_symbol"]
                equities[isin] = UpstoxInstrument(
                    isin=isin,
                    instrument_key=str(row["instrument_key"]),
                    trading_symbol=str(trading_symbol),
                    name=str(row.get("name") or trading_symbol),
                    short_name=str(row["short_name"]) if row.get("short_name") else None,
                    tick_size_paise=int(float(row.get("tick_size") or 0)),
                    lot_size=int(row["lot_size"]) if row.get("lot_size") is not None else None,
                    exchange_token=(
                        str(row["exchange_token"]) if row.get("exchange_token") else None
                    ),
                )
            elif segment == "NSE_INDEX":
                indices[str(row["trading_symbol"]).upper()] = str(row["instrument_key"])
        except (KeyError, TypeError, ValueError):
            # A malformed row (missing a required field, or a value of the
            # wrong shape) must not abort the whole file -- skip it and keep
            # parsing the rest, the same fix M1a applied to the bhavcopy
            # parser for the same failure mode.
            continue
    return UpstoxUniverse(equities, indices)

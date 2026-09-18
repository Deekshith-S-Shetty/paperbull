import csv
import io
import zipfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from paperbull.market_data.nse.urls import uses_udiff

EQUITY_SERIES = frozenset({"EQ", "BE", "BZ", "SM", "ST"})
T2T_SERIES = frozenset({"BE", "BZ"})
SME_SERIES = frozenset({"SM", "ST"})
_SERIES_RANK = {"EQ": 0, "BE": 1, "BZ": 2, "SM": 3, "ST": 4}
_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
    )
}


class ParseError(ValueError):
    pass


@dataclass(frozen=True)
class BhavRow:
    trade_date: date
    isin: str
    symbol: str
    series: str
    name: str | None
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    prev_close: Decimal
    volume: int
    turnover: Decimal
    trades: int | None


@dataclass(frozen=True)
class MalformedRow:
    raw: dict[str, str]
    reason: str


@dataclass(frozen=True)
class ParsedBhavcopy:
    rows: list[BhavRow]
    malformed: list[MalformedRow]


@dataclass(frozen=True)
class DeliveryRow:
    symbol: str
    series: str
    delivery_qty: int | None
    delivery_pct: Decimal | None


@dataclass(frozen=True)
class EquityListing:
    symbol: str
    name: str
    series: str
    isin: str
    listing_date: date | None
    face_value: Decimal | None
    market_lot: int | None


def parse_nse_date(value: str) -> date:
    text = value.strip()
    try:
        if len(text) == 10 and text[4] == "-":
            return date.fromisoformat(text)
        day, mon, year = text.split("-")
        return date(int(year), _MONTHS[mon.upper()], int(day))
    except (ValueError, KeyError) as exc:
        raise ParseError(f"unrecognised NSE date: {value!r}") from exc


def _decimal(raw: dict[str, str], column: str) -> Decimal:
    try:
        value = Decimal(raw[column])
    except (InvalidOperation, KeyError) as exc:
        raise ParseError(f"{column}: invalid number {raw.get(column)!r}") from exc
    if not value.is_finite():
        raise ParseError(f"{column}: non-finite number {raw[column]!r}")
    return value


def _optional_int(column: str, value: str) -> int | None:
    if value in ("", "-"):
        return None
    try:
        return int(Decimal(value))
    except (InvalidOperation, ValueError) as exc:
        raise ParseError(f"{column}: invalid number {value!r}") from exc


def _optional_decimal(column: str, value: str) -> Decimal | None:
    if value in ("", "-"):
        return None
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ParseError(f"{column}: invalid number {value!r}") from exc
    if not parsed.is_finite():
        raise ParseError(f"{column}: non-finite number {value!r}")
    return parsed


def _records(text: str) -> Iterator[dict[str, str]]:
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    header = [h.strip() for h in next(reader, [])]
    for values in reader:
        if not any(v.strip() for v in values):
            continue
        yield {h: v.strip() for h, v in zip(header, values, strict=False) if h}


def read_zip_csv(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = [n for n in archive.namelist() if n.lower().endswith(".csv")]
        if len(names) != 1:
            raise ParseError(f"expected exactly one CSV in archive, found {names}")
        return archive.read(names[0]).decode("utf-8-sig")


def _collect(
    records: Iterator[dict[str, str]], build: Callable[[dict[str, str]], BhavRow | None]
) -> ParsedBhavcopy:
    rows: list[BhavRow] = []
    malformed: list[MalformedRow] = []
    for raw in records:
        try:
            row = build(raw)
        except KeyError as exc:
            malformed.append(MalformedRow(raw, f"missing column: {exc.args[0]}"))
            continue
        except (ParseError, ValueError, ArithmeticError) as exc:
            malformed.append(MalformedRow(raw, str(exc)))
            continue
        if row is not None:
            rows.append(row)
    return ParsedBhavcopy(rows, malformed)


def _udiff_row(raw: dict[str, str]) -> BhavRow | None:
    if raw.get("FinInstrmTp") != "STK" or raw.get("SctySrs") not in EQUITY_SERIES:
        return None
    return BhavRow(
        trade_date=parse_nse_date(raw["TradDt"]),
        isin=raw["ISIN"],
        symbol=raw["TckrSymb"],
        series=raw["SctySrs"],
        name=raw.get("FinInstrmNm") or None,
        open=_decimal(raw, "OpnPric"),
        high=_decimal(raw, "HghPric"),
        low=_decimal(raw, "LwPric"),
        close=_decimal(raw, "ClsPric"),
        prev_close=_decimal(raw, "PrvsClsgPric"),
        volume=int(_decimal(raw, "TtlTradgVol")),
        turnover=_decimal(raw, "TtlTrfVal"),
        trades=_optional_int("TtlNbOfTxsExctd", raw.get("TtlNbOfTxsExctd", "")),
    )


def _legacy_row(raw: dict[str, str]) -> BhavRow | None:
    if raw.get("SERIES") not in EQUITY_SERIES:
        return None
    return BhavRow(
        trade_date=parse_nse_date(raw["TIMESTAMP"]),
        isin=raw["ISIN"],
        symbol=raw["SYMBOL"],
        series=raw["SERIES"],
        name=None,
        open=_decimal(raw, "OPEN"),
        high=_decimal(raw, "HIGH"),
        low=_decimal(raw, "LOW"),
        close=_decimal(raw, "CLOSE"),
        prev_close=_decimal(raw, "PREVCLOSE"),
        volume=int(_decimal(raw, "TOTTRDQTY")),
        turnover=_decimal(raw, "TOTTRDVAL"),
        trades=_optional_int("TOTALTRADES", raw.get("TOTALTRADES", "")),
    )


def parse_udiff(text: str) -> ParsedBhavcopy:
    return _collect(_records(text), _udiff_row)


def parse_legacy(text: str) -> ParsedBhavcopy:
    return _collect(_records(text), _legacy_row)


def parse_bhavcopy(day: date, data: bytes) -> ParsedBhavcopy:
    text = read_zip_csv(data)
    return parse_udiff(text) if uses_udiff(day) else parse_legacy(text)


def parse_delivery(text: str) -> dict[tuple[str, str], DeliveryRow]:
    result: dict[tuple[str, str], DeliveryRow] = {}
    for raw in _records(text):
        series = raw.get("SERIES", "")
        if series not in EQUITY_SERIES:
            continue
        symbol = raw["SYMBOL"]
        result[(symbol, series)] = DeliveryRow(
            symbol,
            series,
            _optional_int("DELIV_QTY", raw.get("DELIV_QTY", "")),
            _optional_decimal("DELIV_PER", raw.get("DELIV_PER", "")),
        )
    return result


def parse_equity_list(text: str) -> list[EquityListing]:
    listings, _ = parse_equity_list_with_errors(text)
    return listings


def parse_equity_list_with_errors(text: str) -> tuple[list[EquityListing], list[MalformedRow]]:
    listings: list[EquityListing] = []
    malformed: list[MalformedRow] = []
    for raw in _records(text):
        try:
            listing_raw = raw.get("DATE OF LISTING", "")
            listings.append(
                EquityListing(
                    symbol=raw["SYMBOL"],
                    name=raw["NAME OF COMPANY"],
                    series=raw["SERIES"],
                    isin=raw["ISIN NUMBER"],
                    listing_date=parse_nse_date(listing_raw) if listing_raw else None,
                    face_value=_optional_decimal("FACE VALUE", raw.get("FACE VALUE", "")),
                    market_lot=_optional_int("MARKET LOT", raw.get("MARKET LOT", "")),
                )
            )
        except KeyError as exc:
            malformed.append(MalformedRow(raw, f"missing column: {exc.args[0]}"))
        except (ParseError, ValueError, ArithmeticError) as exc:
            malformed.append(MalformedRow(raw, str(exc)))
    return listings, malformed


def dedupe_by_isin(rows: Sequence[BhavRow]) -> list[BhavRow]:
    best: dict[str, BhavRow] = {}
    for row in rows:
        current = best.get(row.isin)
        if current is None or _SERIES_RANK[row.series] < _SERIES_RANK[current.series]:
            best[row.isin] = row
    return list(best.values())

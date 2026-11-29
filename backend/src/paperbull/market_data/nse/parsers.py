import csv
import io
import zipfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from paperbull.market_data.nse.urls import FO_UDIFF_FROM, uses_udiff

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


def _lenient_decimal(column: str, value: str) -> Decimal | None:
    """Like `_optional_decimal`, but a malformed value is treated as missing
    rather than raising -- used by parsers that must skip a bad row instead
    of aborting the whole file."""
    try:
        return _optional_decimal(column, value)
    except ParseError:
        return None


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


@dataclass(frozen=True)
class IndexRow:
    name: str
    day: date
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal


@dataclass(frozen=True)
class FlowRow:
    category: str
    day: date
    net_value: Decimal


def parse_index_close(text: str) -> list[IndexRow]:
    rows: list[IndexRow] = []
    for record in _records(text):
        name = record.get("Index Name", "")
        raw_day = record.get("Index Date", "")
        if not name or not raw_day:
            continue
        try:
            day = datetime.strptime(raw_day, "%d-%m-%Y").date()
        except ValueError:
            continue
        close = _lenient_decimal("Closing Index Value", record.get("Closing Index Value", ""))
        if close is None:
            continue
        rows.append(
            IndexRow(
                name=name,
                day=day,
                open=_lenient_decimal("Open Index Value", record.get("Open Index Value", "")),
                high=_lenient_decimal("High Index Value", record.get("High Index Value", "")),
                low=_lenient_decimal("Low Index Value", record.get("Low Index Value", "")),
                close=close,
            )
        )
    return rows


def parse_fo_pcr(data: bytes, *, symbol: str = "NIFTY") -> Decimal | None:
    """Put-call ratio for `symbol`'s index options, from a UDiFF F&O bhavcopy.

    This function reads UDiFF column names (`TckrSymb`, `FinInstrmTp`,
    `OptnTp`, `OpnIntrst`) -- the format NSE's F&O bhavcopy has published
    since the 2024 cutover `uses_udiff` tracks for the equity bhavcopy -- so
    the instrument-type code it filters on must be UDiFF's own: `IDO` for
    index options. (UDiFF's other FO codes are `IDF` for index futures and
    `STO`/`STF` for stock options/futures -- none of which are a Nifty PCR
    input.) The legacy format's code for the same concept is the superficially
    similar `OPTIDX`, under *different* column names (`SYMBOL`, `INSTRUMENT`,
    `OPTION_TYP`) that this function does not read at all. Accepting `OPTIDX`
    here "for safety" would not make this function parse legacy files -- it
    would just resurrect the exact ambiguity that cost this parser two months
    silently returning `None` against every real UDiFF file: `OPTIDX` can
    never match a file whose columns this function reads, so a filter that
    accepts it carries a dead branch that *looks* like legacy support while
    providing none. Legacy support needs a second column mapping as well as a
    second code -- see `parse_fo_pcr_legacy`.
    """
    text = read_zip_csv(data)
    call_oi = put_oi = Decimal(0)
    for record in csv.DictReader(io.StringIO(text)):
        if (record.get("TckrSymb") or "").strip() != symbol:
            continue
        if (record.get("FinInstrmTp") or "").strip() != "IDO":
            continue
        oi = _lenient_decimal("OpnIntrst", (record.get("OpnIntrst") or "").strip()) or Decimal(0)
        option_type = (record.get("OptnTp") or "").strip().upper()
        if option_type == "CE":
            call_oi += oi
        elif option_type == "PE":
            put_oi += oi
    if call_oi == 0:
        return None
    return (put_oi / call_oi).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def parse_fo_pcr_legacy(data: bytes, *, symbol: str = "NIFTY") -> Decimal | None:
    """Put-call ratio for `symbol`'s index options, from a legacy F&O bhavcopy.

    The legacy format (pre-2024-01-01) uses different column names (`SYMBOL`,
    `INSTRUMENT`, `OPTION_TYP`, `OPEN_INT`) and a different instrument-type
    code (`OPTIDX` for index options, `FUTSTK` for stock futures, etc.).
    This function sums `OPEN_INT` over `SYMBOL == symbol` and
    `INSTRUMENT == "OPTIDX"`, split by `OPTION_TYP` `CE`/`PE`, and returns
    put/call quantized to 4 dp ROUND_HALF_UP. Returns None when call OI is 0.

    **The `INSTRUMENT == "OPTIDX"` check is a documented defensive guard,
    kept deliberately even though it has no reachable target against real
    NSE data (T1-R2).** Every real FUTIDX/FUTSTK row carries `OPTION_TYP=XX`,
    which the `CE`/`PE` branches below already exclude on their own --
    the same structural reason `parse_fo_pcr`'s `IDF` futures rows never
    reach its accumulators. Removing this filter changes no real output; it
    stays for the same reason `parse_fo_pcr`'s parallel check does: mirroring
    the sibling parser's shape, and standing ready if NSE ever reuses an
    option-type code across instrument types.
    """
    text = read_zip_csv(data)
    call_oi = put_oi = Decimal(0)
    for record in _records(text):
        if (record.get("SYMBOL") or "").strip() != symbol:
            continue
        if (record.get("INSTRUMENT") or "").strip() != "OPTIDX":
            continue
        oi = _lenient_decimal("OPEN_INT", (record.get("OPEN_INT") or "").strip()) or Decimal(0)
        option_type = (record.get("OPTION_TYP") or "").strip().upper()
        if option_type == "CE":
            call_oi += oi
        elif option_type == "PE":
            put_oi += oi
    if call_oi == 0:
        return None
    return (put_oi / call_oi).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def parse_fo_pcr_for(day: date, data: bytes) -> Decimal | None:
    """F&O PCR parser dispatcher: legacy before FO_UDIFF_FROM, UDiFF after."""
    if day < FO_UDIFF_FROM:
        return parse_fo_pcr_legacy(data)
    return parse_fo_pcr(data)


def parse_fii_dii(payload: object) -> list[FlowRow]:
    if not isinstance(payload, list):
        raise ParseError("unexpected fii/dii payload")
    categories = {"FII/FPI": "fii", "FII": "fii", "DII": "dii"}
    rows: list[FlowRow] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        category = categories.get(str(entry.get("category", "")).strip())
        net = _lenient_decimal("netValue", str(entry.get("netValue", "")).strip())
        raw_day = str(entry.get("date", "")).strip()
        if category is None or net is None or not raw_day:
            continue
        try:
            day = datetime.strptime(raw_day, "%d-%b-%Y").date()
        except ValueError:
            continue
        rows.append(FlowRow(category=category, day=day, net_value=net))
    return rows

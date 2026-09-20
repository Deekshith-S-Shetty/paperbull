from typing import Any

Row = tuple[str, float, float, float, float, int]


def download_rows(tickers: list[str], **kwargs: Any) -> dict[str, list[Row]]:
    import yfinance  # imported lazily: the dependency is optional at runtime

    frame = yfinance.download(
        tickers=tickers, group_by="ticker", progress=False, auto_adjust=False, **kwargs
    )
    if frame is None or frame.empty:
        return {}
    rows: dict[str, list[Row]] = {}
    for ticker in tickers:
        part = frame[ticker] if len(tickers) > 1 else frame
        rows[ticker] = [
            (
                index.isoformat(),
                float(record["Open"]),
                float(record["High"]),
                float(record["Low"]),
                float(record["Close"]),
                int(record["Volume"]),
            )
            for index, record in part.dropna().iterrows()
        ]
    return rows

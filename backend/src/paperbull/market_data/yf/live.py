from typing import Any

import pandas as pd

Row = tuple[str, float, float, float, float, int]


def download_rows(tickers: list[str], **kwargs: Any) -> dict[str, list[Row]]:
    import yfinance  # imported lazily: the dependency is optional at runtime

    frame = yfinance.download(
        tickers=tickers, group_by="ticker", progress=False, auto_adjust=False, **kwargs
    )
    if frame is None or frame.empty:
        return {}
    rows: dict[str, list[Row]] = {}

    # yfinance returns MultiIndex columns when tickers are present (even with single ticker)
    is_multiindex = isinstance(frame.columns, pd.MultiIndex)

    for ticker in tickers:
        # Skip tickers not in the response
        if is_multiindex and ticker not in frame.columns.get_level_values(0):
            continue

        part = frame[ticker] if is_multiindex else frame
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

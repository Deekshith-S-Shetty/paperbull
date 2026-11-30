"""The Market Mood Score (spec §6.2, §2.2: *"sentiment | ... market mood score"*).

`sentiment` consumes `market_data` (candles, `market_series`, breadth) and
never the reverse (Ruling R-J). It holds the component registry, feature
assembly, the percentile engine, the walk-forward fit, composition and
regime labelling, storage, the nightly job, the history command and the
`/market/mood` route.
"""

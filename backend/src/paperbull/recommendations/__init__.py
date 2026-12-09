"""The Strategy Arena (spec §2.2: *"recommendations | Strategy Arena

(strategies, backtests, champions), features, labels, models,
recommendations, outcomes, explanations | api"*).

`recommendations` may import `research`, `trading`, `sentiment` and
`market_data`; only `api/` and `worker/` import it (R-M). Everything Arena
-- the entrant registry, the backtest cycle, the model-portfolio runner,
live results, champion evaluation, storage and the `/arena` routes -- lives
under `recommendations/arena/`.
"""

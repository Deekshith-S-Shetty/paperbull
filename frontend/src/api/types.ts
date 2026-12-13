import type { components } from "./schema";

export type Instrument = components["schemas"]["InstrumentOut"];
export type CandleOut = components["schemas"]["CandleOut"];
export type Candles = components["schemas"]["CandlesOut"];
// `/candles` serves daily bars unless it is asked for `interval=1m`, so the
// daily callers get the narrowed shape rather than the union.
export type DailyCandles = Omit<Candles, "candles"> & { candles: CandleOut[] };
export type JobRun = components["schemas"]["JobRunOut"];
export type SystemStatus = components["schemas"]["SystemStatusOut"];
export type Quote = components["schemas"]["QuoteOut"];
export type Quotes = components["schemas"]["QuotesOut"];
export type FeedStatus = components["schemas"]["FeedOut"];
export type MarketMood = components["schemas"]["MarketMoodOut"];
export type MoodPoint = components["schemas"]["MoodPointOut"];
export type MoodScore = components["schemas"]["MoodScoreOut"];
export type MoodComponent = components["schemas"]["MoodComponentOut"];
export type MinuteCandle = components["schemas"]["MinuteCandleOut"];
export type Portfolio = components["schemas"]["PortfolioOut"];
export type Holding = components["schemas"]["HoldingOut"];
export type ExitPlanIn = components["schemas"]["ExitPlanIn"];
export type ExitPlanOut = components["schemas"]["ExitPlanOut"];
export type Order = components["schemas"]["OrderOut"];
export type Fill = components["schemas"]["FillOut"];
export type PlacedOrder = components["schemas"]["PlaceOrderOut"];
export type OrderPreview = components["schemas"]["OrderPreviewOut"];
export type WatchlistItem = components["schemas"]["WatchlistItemOut"];
export type OrderIn = components["schemas"]["OrderIn"];
export type PortfolioSnapshots = components["schemas"]["PortfolioSnapshotsOut"];
export type SnapshotPoint = components["schemas"]["SnapshotPointOut"];
export type BenchmarkPoint = components["schemas"]["BenchmarkPointOut"];
// The generated OrderOut types `status` as a plain string; these unions are the
// values the backend's enums actually emit, and narrowing them here keeps every
// screen's switch statements exhaustive.
export type OrderStatus = "pending" | "filled" | "cancelled" | "rejected" | "expired";
// `OrderOut` carries no `trigger_reason` field (a hand-placed order has
// none at all), so this union cannot be narrowed from the generated schema
// the way `OrderStatus` is -- it mirrors the three values the trigger
// engine's own `TriggerReason` enum (backend `trading/enums.py`) can set,
// which is exactly what `?trigger_reason=` on `GET .../orders` accepts.
export type TriggerReason = "stop_loss" | "target" | "exit_date";
export type OrderSide = OrderIn["side"];
export type OrderType = OrderIn["type"];
export type Validity = NonNullable<OrderIn["validity"]>;

// M3e Task 9 -- the Arena leaderboard (`GET /arena`). Every money/ratio
// field inside these is a `Decimal` string, per the Global Constraints: no
// money or ratio arithmetic happens on this side of the wire, only display.
export type ArenaResponse = components["schemas"]["ArenaOut"];
export type ArenaRow = components["schemas"]["RowOut"];
export type ArenaWindow = components["schemas"]["WindowOut"];
export type ArenaCurvesOut = components["schemas"]["CurvesOut"];
export type ArenaCurveSeries = components["schemas"]["CurveSeriesOut"];
export type ArenaCurvePoint = components["schemas"]["CurvePointOut"];
export type ArenaExtended = components["schemas"]["ExtendedOut"];
// `RowOut.horizon`/`ArenaOut`'s own query param share this shape; the
// benchmark's row carries the literal `"benchmark"` instead (T8-R6), which
// is deliberately not part of this union -- nothing on this side ever
// *requests* horizon=benchmark, it only ever reads one off a row.
export type ArenaHorizon = "swing" | "positional" | "long_term";
export type ArenaRanking = "default" | "max_return";
export type ArenaMode = "backtest" | "live";

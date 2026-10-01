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
export type MinuteCandle = components["schemas"]["MinuteCandleOut"];
export type Portfolio = components["schemas"]["PortfolioOut"];
export type Holding = components["schemas"]["HoldingOut"];
export type Order = components["schemas"]["OrderOut"];
export type Fill = components["schemas"]["FillOut"];
export type PlacedOrder = components["schemas"]["PlaceOrderOut"];

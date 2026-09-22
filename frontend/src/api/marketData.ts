import { apiFetch } from "./client";
import type { DailyCandles, FeedStatus, Instrument, MarketMood, Quotes, SystemStatus } from "./types";

export const marketDataApi = {
  search: (query: string, limit = 10) =>
    apiFetch<Instrument[]>(`/instruments?search=${encodeURIComponent(query)}&limit=${limit}`),
  instrument: (id: number) => apiFetch<Instrument>(`/instruments/${id}`),
  candles: (id: number, from: string, to: string) =>
    apiFetch<DailyCandles>(`/instruments/${id}/candles?from=${from}&to=${to}`),
  systemStatus: () => apiFetch<SystemStatus>("/system/status"),
  quotes: (ids: number[]) => apiFetch<Quotes>(`/quotes?instrument_ids=${ids.join(",")}`),
  feed: () => apiFetch<FeedStatus>("/market/feed"),
  mood: () => apiFetch<MarketMood>("/market/mood"),
};

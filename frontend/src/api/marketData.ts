import { apiFetch } from "./client";
import type { Candles, Instrument, SystemStatus } from "./types";

export const marketDataApi = {
  search: (query: string, limit = 10) =>
    apiFetch<Instrument[]>(`/instruments?search=${encodeURIComponent(query)}&limit=${limit}`),
  instrument: (id: number) => apiFetch<Instrument>(`/instruments/${id}`),
  candles: (id: number, from: string, to: string) =>
    apiFetch<Candles>(`/instruments/${id}/candles?from=${from}&to=${to}`),
  systemStatus: () => apiFetch<SystemStatus>("/system/status"),
};

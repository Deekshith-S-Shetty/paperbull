import { useEffect, useMemo, useRef, useState } from "react";
import type { FeedStatus } from "../api/types";

export type LiveTick = {
  instrumentId: number;
  price: string;
  changePct: string | null;
  ts: string;
  mode: string;
  source: string;
};

const BACKOFF_MS = [1000, 2000, 5000, 10000, 30000];
// A connection only "counts" as recovered once it has stayed open this long.
// A server that accepts the handshake and immediately closes it again (a
// rejected subscribe, a flapping proxy) must not reset the backoff on every
// cycle — that would turn into a reconnect storm at the fastest interval.
const STABLE_MS = 3000;

export function makeSocketUrl(location: { protocol: string; host: string }): string {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${location.host}/api/v1/ws`;
}

export function useLiveTicks(instrumentIds: number[]) {
  const key = useMemo(() => [...instrumentIds].sort((a, b) => a - b).join(","), [instrumentIds]);
  const [ticks, setTicks] = useState<Record<number, LiveTick>>({});
  const [feed, setFeed] = useState<FeedStatus | null>(null);
  const [connected, setConnected] = useState(false);
  const attempt = useRef(0);

  useEffect(() => {
    if (!key) return;
    const ids = key.split(",").map(Number);
    let socket: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let stableTimer: ReturnType<typeof setTimeout> | undefined;
    let closed = false;

    const connect = () => {
      if (closed) return;
      socket = new WebSocket(makeSocketUrl(window.location));
      socket.onopen = () => {
        setConnected(true);
        socket?.send(JSON.stringify({ action: "subscribe", instrument_ids: ids }));
        stableTimer = setTimeout(() => {
          attempt.current = 0;
        }, STABLE_MS);
      };
      socket.onmessage = (event) => {
        const payload = JSON.parse(event.data as string);
        if (payload.type === "tick") {
          setTicks((current) => ({
            ...current,
            [payload.instrument_id]: {
              instrumentId: payload.instrument_id,
              price: payload.price,
              changePct: payload.change_pct,
              ts: payload.ts,
              mode: payload.mode,
              source: payload.source,
            },
          }));
          // `data_status` is spec §8's name for this event (the fifth of
          // `tick`, `order_update`, `fill`, `trigger_fired`, `data_status`).
          // The wire sent `feed` for four milestones; the spec is the
          // authority and this is the matching name. `GET /market/feed` and
          // the `feed` field on `/quotes` are unrelated identifiers and keep
          // their own names, which is why the state below is still `feed`.
        } else if (payload.type === "data_status") {
          setFeed(payload as FeedStatus);
        }
      };
      socket.onclose = () => {
        setConnected(false);
        if (stableTimer) clearTimeout(stableTimer);
        if (closed) return;
        const delay = BACKOFF_MS[Math.min(attempt.current, BACKOFF_MS.length - 1)];
        attempt.current += 1;
        retry = setTimeout(connect, delay);
      };
      socket.onerror = () => socket?.close();
    };

    connect();
    return () => {
      closed = true;
      if (retry) clearTimeout(retry);
      if (stableTimer) clearTimeout(stableTimer);
      socket?.close();
    };
  }, [key]);

  return { ticks, feed, connected };
}

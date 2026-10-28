import { useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { makeSocketUrl } from "./useLiveTicks";

const BACKOFF_MS = [1000, 2000, 5000, 10000, 30000];
// Mirrors useLiveTicks' STABLE_MS: a connection only "counts" as recovered
// once it has stayed open this long, so a server that accepts the handshake
// and immediately drops it again does not reset the backoff on every cycle.
const STABLE_MS = 3000;

type OrderEventType = "order_update" | "fill" | "trigger_fired";

// Deliberately thin: `events.py` hand-rolls this frame's JSON rather than
// reusing the Pydantic models the HTTP responses use, so the two shapes are
// not guaranteed identical. The only fields this hook actually trusts are
// the ones routing decisions need -- which portfolio and instrument the
// event belongs to -- never anything priced, quantified or otherwise
// money-shaped. A frame is a signal that something changed, not the changed
// data itself; the refetch this hook triggers is what supplies the figures,
// from the same server-owned source the rest of the app already reads.
type OrderEventFrame = {
  type: OrderEventType;
  order: {
    portfolio_id: number;
    instrument_id: number;
  };
};

function parseOrderEvent(raw: string): OrderEventFrame | null {
  let payload: unknown;
  try {
    payload = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof payload !== "object" || payload === null) return null;
  const { type, order } = payload as Record<string, unknown>;
  if (type !== "order_update" && type !== "fill" && type !== "trigger_fired") return null;
  if (typeof order !== "object" || order === null) return null;
  const { portfolio_id, instrument_id } = order as Record<string, unknown>;
  if (typeof portfolio_id !== "number" || typeof instrument_id !== "number") return null;
  return { type, order: { portfolio_id, instrument_id } };
}

/**
 * Keeps the Orders screen (and anything else reading the same queries) live:
 * an `order_update`, `fill` or `trigger_fired` frame on `/ws` invalidates the
 * TanStack Query caches it affects, and the next render's refetch supplies
 * the real figures. This never patches a query's cached data from the
 * frame's own payload -- that would be the client-side money arithmetic the
 * project's constraints forbid, and it would also lean on `events.py`'s frame
 * shape staying byte-for-byte identical to the HTTP response shape, which is
 * not guaranteed.
 *
 * The socket connects to the same `/ws` the tick stream uses (see
 * `useLiveTicks.ts`) rather than a second endpoint: `market_data/ws.py`
 * already relays order, fill and trigger events to the connection's own
 * authenticated user on every connection, with no subscribe frame required,
 * so there is nothing a second transport would add. Server-side filtering
 * only narrows to "this user's own events" (`OrderRelay.frame_for`) -- a
 * trader can hold more than one portfolio, so this hook adds the one filter
 * the server does not: ignore an event for a portfolio other than the one
 * `portfolioId` names, so switching portfolios (or another portfolio's
 * background trigger firing) never invalidates a screen the user is not
 * looking at.
 */
export function useLiveOrders(portfolioId: number | null): void {
  const queryClient = useQueryClient();

  useEffect(() => {
    if (portfolioId === null) return;
    let socket: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let stableTimer: ReturnType<typeof setTimeout> | undefined;
    let closed = false;
    let attempt = 0;

    const connect = () => {
      if (closed) return;
      socket = new WebSocket(makeSocketUrl(window.location));
      socket.onopen = () => {
        stableTimer = setTimeout(() => {
          attempt = 0;
        }, STABLE_MS);
      };
      socket.onmessage = (event) => {
        const frame = parseOrderEvent(event.data as string);
        if (frame === null || frame.order.portfolio_id !== portfolioId) return;

        void queryClient.invalidateQueries({ queryKey: ["orders", portfolioId] });

        // A fill changes a position, not just an order, so both the fills
        // ledger and the holding it settled into need refreshing alongside
        // the order itself.
        if (frame.type === "fill" || frame.type === "trigger_fired") {
          void queryClient.invalidateQueries({ queryKey: ["fills", portfolioId] });
          void queryClient.invalidateQueries({ queryKey: ["holdings", portfolioId] });
        }

        // fills.py's sell branch deletes a holding's exit plan the moment
        // its quantity reaches zero ("a position reaching zero spends its
        // plan"), unconditionally -- not only when a trigger caused it. So
        // the plan may be gone after *either* event: `fire_trigger`
        // (triggers.py) always sells the full quantity and so always zeroes
        // the position, while a plain `fill` zeroes it whenever it happens
        // to be a full manual exit.
        //
        // Both therefore invalidate the plan. An earlier version keyed this
        // on `trigger_fired` alone, reasoning that a plain fill is "not
        // guaranteed" to spend the plan -- which is true, and is exactly
        // why it must be covered: not guaranteed means *sometimes*, and in
        // the sometimes case `OrderTicket`'s cached plan outlives the plan
        // itself, so the ticket offers to keep or replace something the
        // server has already deleted. Over-invalidating costs one refetch
        // of a single key; under-invalidating shows a plan that does not
        // exist, which is the class of defect M2b's fix wave spent a round
        // closing.
        if (frame.type === "fill" || frame.type === "trigger_fired") {
          void queryClient.invalidateQueries({
            queryKey: ["exit-plan", portfolioId, frame.order.instrument_id],
          });
        }
      };
      socket.onclose = () => {
        if (stableTimer) clearTimeout(stableTimer);
        if (closed) return;
        const delay = BACKOFF_MS[Math.min(attempt, BACKOFF_MS.length - 1)];
        attempt += 1;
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
  }, [portfolioId, queryClient]);
}

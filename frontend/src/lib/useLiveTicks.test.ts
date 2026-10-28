import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FakeSocket, mockWebSocket } from "../test/socketMock";
import { makeSocketUrl, useLiveTicks } from "./useLiveTicks";

afterEach(() => vi.unstubAllGlobals());

describe("useLiveTicks", () => {
  it("builds a wss url on https", () => {
    expect(makeSocketUrl({ protocol: "https:", host: "app.example" })).toBe("wss://app.example/api/v1/ws");
    expect(makeSocketUrl({ protocol: "http:", host: "localhost:5173" })).toBe("ws://localhost:5173/api/v1/ws");
  });

  it("subscribes to the requested instruments and records ticks", async () => {
    mockWebSocket();
    const { result } = renderHook(() => useLiveTicks([7]));
    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    await waitFor(() => expect(result.current.connected).toBe(true));
    expect(JSON.parse(socket.sent[0])).toEqual({ action: "subscribe", instrument_ids: [7] });

    act(() => socket.emit({ type: "data_status", state: "live", source: "upstox_ws", mode: "live", delayed: false, detail: "", market_open: true, since: null, upstox_token_expires_on: null, upstox_token_days_left: null }));
    act(() => socket.emit({ type: "tick", instrument_id: 7, price: "1257.50", change_pct: "-1.30", ts: "2026-09-11T09:45:00Z", mode: "live", source: "upstox_ws" }));

    await waitFor(() => expect(result.current.ticks[7]?.price).toBe("1257.50"));
    expect(result.current.feed?.state).toBe("live");
  });

  it("does not open a socket without instruments", () => {
    mockWebSocket();
    renderHook(() => useLiveTicks([]));
    expect(FakeSocket.instances).toHaveLength(0);
  });

  it("closes the socket on unmount", () => {
    mockWebSocket();
    const { unmount } = renderHook(() => useLiveTicks([7]));
    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    unmount();
    expect(socket.readyState).toBe(3);
  });

  it("escalates the reconnect backoff when opens don't stick", () => {
    // A server that accepts the handshake and immediately closes it again
    // (a rejected subscribe, a flapping proxy) must not reset the backoff on
    // every cycle — that would reconnect at the fastest interval forever
    // instead of escalating through the backoff schedule.
    vi.useFakeTimers();
    mockWebSocket();
    const setTimeoutSpy = vi.spyOn(globalThis, "setTimeout");
    renderHook(() => useLiveTicks([7]));

    const delays: number[] = [];
    for (let i = 0; i < 3; i++) {
      const socket = FakeSocket.instances[i];
      act(() => {
        socket.open();
        socket.close();
      });
      // The reconnect timer is scheduled last in this cycle (after onopen's
      // "has this connection stayed up?" timer, which never gets to fire).
      const [, delay] = setTimeoutSpy.mock.calls.at(-1) as [unknown, number];
      delays.push(delay);
      act(() => {
        vi.advanceTimersByTime(delay);
      });
    }

    expect(delays).toEqual([1000, 2000, 5000]);
    vi.useRealTimers();
  });
});

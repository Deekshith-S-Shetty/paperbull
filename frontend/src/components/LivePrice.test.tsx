import { act, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { FakeSocket, mockWebSocket } from "../test/socketMock";
import { LivePrice } from "./LivePrice";

const feed = { state: "live", source: "upstox_ws", mode: "live", since: null, detail: "", market_open: true, delayed: false, upstox_token_expires_on: null, upstox_token_days_left: null };

afterEach(() => vi.unstubAllGlobals());

describe("LivePrice", () => {
  it("shows the seeded quote then updates from the socket", async () => {
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: { quotes: [{ instrument_id: 7, price: "1257.5000", close: "1274.0000", change_pct: "-1.30", volume: 100, ts: "2026-09-11T09:45:00Z", source: "upstox_ws", mode: "live" }], feed },
      }),
    });
    mockWebSocket();
    renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1274.00" fallbackDate="2026-09-10" />);

    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,257.50");
    expect(screen.getByTestId("live-change")).toHaveTextContent("-1.30%");

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    act(() => socket.emit({ type: "tick", instrument_id: 7, price: "1300.00", change_pct: "2.04", ts: "2026-09-11T09:46:00Z", mode: "live", source: "upstox_ws" }));
    await waitFor(() => expect(screen.getByTestId("live-price")).toHaveTextContent("₹1,300.00"));
  });

  it("falls back to the last close when nothing is streaming", async () => {
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: { quotes: [], feed: { ...feed, state: "off", mode: null, delayed: true, market_open: false } },
      }),
    });
    mockWebSocket();
    renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1274.00" fallbackDate="2026-09-10" />);
    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,274.00");
    expect(screen.getByText(/Close on 2026-09-10/)).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Market closed");
  });
});

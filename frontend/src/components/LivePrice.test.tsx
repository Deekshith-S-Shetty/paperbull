import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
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
    expect(screen.getByTestId("live-change")).toHaveTextContent("−1.30%");

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    act(() => socket.emit({ type: "tick", instrument_id: 7, price: "1300.00", change_pct: "2.04", ts: "2026-09-11T09:46:00Z", mode: "live", source: "upstox_ws" }));
    await waitFor(() => expect(screen.getByTestId("live-price")).toHaveTextContent("₹1,300.00"));
  });

  it("takes the badge from the tick itself when the data_status frame disagrees", async () => {
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: { quotes: [{ instrument_id: 7, price: "1257.5000", close: "1274.0000", change_pct: "-1.30", volume: 100, ts: "2026-09-11T09:45:00Z", source: "upstox_ws", mode: "live" }], feed },
      }),
    });
    mockWebSocket();
    renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1274.00" fallbackDate="2026-09-10" />);
    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,257.50");

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    // The data_status frame says live — only re-sent at connect and every 30s,
    // so it lags a mid-session degrade to yfinance by up to half a minute.
    act(() => socket.emit({ type: "data_status", state: "live", source: "upstox_ws", mode: "live", delayed: false, detail: "", market_open: true, since: null, upstox_token_expires_on: null, upstox_token_days_left: null }));
    // The tick that is actually on screen says otherwise, and it wins.
    act(() => socket.emit({ type: "tick", instrument_id: 7, price: "1300.00", change_pct: "2.04", ts: "2026-09-11T09:46:00Z", mode: "delayed", source: "yfinance" }));

    await waitFor(() => expect(screen.getByTestId("live-price")).toHaveTextContent("₹1,300.00"));
    // Not "Delayed · yfinance": the producer's name is not something a
    // trader reads. The badge says which kind of stale it is; the full detail
    // stays in its title attribute.
    expect(screen.getByRole("status")).toHaveTextContent("Delayed");
    expect(screen.getByRole("status")).not.toHaveTextContent("yfinance");
    expect(screen.getByRole("status")).not.toHaveTextContent("Live");
  });

  it("lets a stale feed win over the last tick it received", async () => {
    // A tick is sticky — useLiveTicks never clears or ages one out — so during
    // a total mid-session outage no new tick arrives and the last one would pin
    // the badge at 🟢 Live indefinitely, exactly when the API has correctly
    // marked the feed stale. A tick may narrow the badge, never widen it.
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: { quotes: [{ instrument_id: 7, price: "1257.5000", close: "1274.0000", change_pct: "-1.30", volume: 100, ts: "2026-09-11T09:45:00Z", source: "upstox_ws", mode: "live" }], feed },
      }),
    });
    mockWebSocket();
    renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1274.00" fallbackDate="2026-09-10" />);
    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,257.50");

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    act(() => socket.emit({ type: "tick", instrument_id: 7, price: "1300.00", change_pct: "2.04", ts: "2026-09-11T09:46:00Z", mode: "live", source: "upstox_ws" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Live"));

    // Everything then stops producing. No further tick will ever arrive.
    act(() => socket.emit({ type: "data_status", state: "stale", source: "upstox_ws", mode: null, delayed: true, detail: "no update for 200s", market_open: true, since: null, upstox_token_expires_on: null, upstox_token_days_left: null }));

    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Stale"));
    expect(screen.getByRole("status")).not.toHaveTextContent("Live");
    // The last known price stays on screen; only the badge tells the truth.
    expect(screen.getByTestId("live-price")).toHaveTextContent("₹1,300.00");
  });

  it("lets a market-closed feed win over the last tick of the session", async () => {
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: { quotes: [{ instrument_id: 7, price: "1257.5000", close: "1274.0000", change_pct: "-1.30", volume: 100, ts: "2026-09-11T09:45:00Z", source: "upstox_ws", mode: "live" }], feed },
      }),
    });
    mockWebSocket();
    renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1274.00" fallbackDate="2026-09-10" />);
    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,257.50");

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    // The final tick of the session, at 15:29 IST.
    act(() => socket.emit({ type: "tick", instrument_id: 7, price: "1300.00", change_pct: "2.04", ts: "2026-09-11T09:59:00Z", mode: "live", source: "upstox_ws" }));
    act(() => socket.emit({ type: "data_status", state: "off", source: "", mode: null, delayed: true, detail: "market closed", market_open: false, since: null, upstox_token_expires_on: null, upstox_token_days_left: null }));

    // The tick knows nothing about the session, so it must not assert one.
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Market closed"));
    expect(screen.getByRole("status")).not.toHaveTextContent("Delayed");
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

  it("shows the known close as soon as the first attempt fails, rather than waiting out every retry", async () => {
    let calls = 0;
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => {
        calls += 1;
        if (calls === 1) {
          return { status: 500, body: { error: { code: "internal_error", message: "boom", request_id: "r" } } };
        }
        return {
          status: 200,
          body: { quotes: [{ instrument_id: 7, price: "1257.5000", close: "1274.0000", change_pct: "-1.30", volume: 100, ts: "2026-09-11T09:45:00Z", source: "upstox_ws", mode: "live" }], feed },
        };
      },
    });
    mockWebSocket();
    // A dedicated client so this one query retries once (the shared test
    // client disables retries) — that's what keeps `isLoading` true across
    // the failed-then-succeeded attempts this test exercises.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <LivePrice instrumentId={7} fallbackClose="1274.00" fallbackDate="2026-09-10" />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // The first attempt fails; the query is still "loading" (it's retrying),
    // but the known EOD close should already be on screen, not a spinner.
    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,274.00");
    // The retry then succeeds and the seeded quote takes over.
    await waitFor(() => expect(screen.getByTestId("live-price")).toHaveTextContent("₹1,257.50"));
  });

  it("never shows a live badge over a stale fallback price when only the quote request fails", async () => {
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 500,
        body: { error: { code: "internal_error", message: "boom", request_id: "r" } },
      }),
    });
    mockWebSocket();
    renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1274.00" fallbackDate="2026-09-10" />);

    // The socket connects and reports a healthy, live feed — but that's a
    // statement about the connection, not about this particular price. The
    // /quotes request for this instrument has failed, so nothing but the
    // fallback close is actually on screen.
    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    act(() => socket.emit({ type: "data_status", state: "live", source: "upstox_ws", mode: "live", delayed: false, detail: "", market_open: true, since: null, upstox_token_expires_on: null, upstox_token_days_left: null }));

    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,274.00");
    expect(screen.getByText(/Close on 2026-09-10/)).toBeInTheDocument();
    // No badge at all — and specifically never a "Live" pill — over a price
    // that didn't actually come from the feed.
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("never shows a live badge over a seeded eod_close fallback, even while the feed itself is live", async () => {
    // /quotes now synthesises a quote from the last daily close when the
    // market is shut (mode="delayed", source="eod_close") instead of
    // omitting the instrument. The *feed* frame can still say the socket
    // connection itself is live -- that must never leak through as a green
    // Live badge over a stale close that arrived with no tick at all.
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: {
          quotes: [
            {
              instrument_id: 7,
              price: "1250.0000",
              close: "1200.0000",
              change_pct: "4.17",
              volume: 1000,
              ts: "2026-10-01T10:00:00Z",
              source: "eod_close",
              mode: "delayed",
            },
          ],
          feed,
        },
      }),
    });
    mockWebSocket();
    renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1200.00" fallbackDate="2026-09-30" />);

    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,250.00");
    // "At last close", not "Delayed · eod_close": a token no user knows,
    // hiding the one fact worth saying. `MAX_CANDLE_AGE` is a year, so
    // "Delayed" over this price can be out by months.
    expect(screen.getByRole("status")).toHaveTextContent("At last close");
    expect(screen.getByRole("status")).not.toHaveTextContent("eod_close");
    expect(screen.getByRole("status")).not.toHaveTextContent("Live");
  });

  it("names the date in the as-of label when a seeded quote is not from today", async () => {
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: {
          quotes: [
            {
              instrument_id: 7,
              price: "1250.0000",
              close: "1200.0000",
              change_pct: "4.17",
              volume: 1000,
              ts: "2026-10-01T10:00:00Z",
              source: "eod_close",
              mode: "delayed",
            },
          ],
          feed: { ...feed, state: "off", mode: null, delayed: true, market_open: false },
        },
      }),
    });
    mockWebSocket();
    // The component reads the wall clock directly, so pin "now" well clear of
    // the quote's own date rather than letting this test rot the day it's run
    // on 1 Oct.
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-10-05T06:00:00Z"));
    try {
      renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1200.00" fallbackDate="2026-09-30" />);
      expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,250.00");
      // The synthesised ts carries the candle's own close instant precisely so
      // this can say "as of the 1 Oct close" -- a bare time would read as today.
      expect(screen.getByText(/2026-10-01/)).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});

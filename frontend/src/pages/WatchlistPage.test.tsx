import { onlineManager } from "@tanstack/react-query";
import { act, cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { FakeSocket, mockWebSocket } from "../test/socketMock";
import { WatchlistPage } from "./WatchlistPage";

const item = { instrument_id: 7, symbol: "RELIANCE", name: "Reliance Industries Ltd" };
const quotes = {
  quotes: [
    {
      instrument_id: 7,
      price: "1300.0000",
      close: "1250.0000",
      change_pct: "4.00",
      volume: 100,
      ts: "2026-09-30T04:05:00Z",
      source: "upstox_ws",
      mode: "live",
    },
  ],
  feed: {
    state: "live",
    source: "upstox_ws",
    mode: "live",
    since: null,
    detail: "",
    market_open: true,
    delayed: false,
    upstox_token_expires_on: null,
    upstox_token_days_left: null,
  },
};

// WatchlistPage subscribes to live ticks via useLiveTicks whenever the list
// isn't empty, which opens a real WebSocket on mount -- see
// HoldingsTable.test.tsx for the full reasoning. Arming the fake socket for
// every test here is harmless for the empty-list cases below: useLiveTicks
// returns before constructing a socket when the id list is empty.
// Block body, not `() => mockWebSocket()`: mockWebSocket() returns the
// FakeSocket class itself, and an arrow function's implicit return would
// hand that back to Vitest as this hook's teardown, which Vitest then
// invokes as a plain function -- "Class constructor FakeSocket cannot be
// invoked without 'new'".
beforeEach(() => {
  mockWebSocket();
});
afterEach(() => vi.unstubAllGlobals());

describe("WatchlistPage", () => {
  it("lists watched stocks with their price and day change", async () => {
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [item] }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({ status: 200, body: quotes }),
    });
    renderWithProviders(<WatchlistPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
    // The quotes request is a second, independent fetch fired only once the
    // watchlist has resolved, so it has not necessarily settled the instant
    // the link above appears -- find, not get, for the first assertion on it.
    expect(await screen.findByText("₹1,300.00")).toBeInTheDocument();
    expect(screen.getByText("+4.00%")).toBeInTheDocument();
    // The quote's own mode is "live", so no stale-data marker should render.
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("layers a live tick over the quote that seeded the row", async () => {
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [item] }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({ status: 200, body: quotes }),
    });
    renderWithProviders(<WatchlistPage />);
    await screen.findByRole("link", { name: "RELIANCE" });
    expect(await screen.findByText("₹1,300.00")).toBeInTheDocument();

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    act(() =>
      socket.emit({
        type: "tick",
        instrument_id: 7,
        price: "1310.5000",
        change_pct: "4.84",
        ts: "2026-09-30T04:06:00Z",
        mode: "live",
        source: "upstox_ws",
      }),
    );

    // The tick is strictly newer than the quote that seeded the row, so it
    // wins -- deleting the tick-layering loop in WatchlistPage would leave
    // this row stuck on the quote's price forever.
    expect(screen.getByText("₹1,310.50")).toBeInTheDocument();
    expect(screen.getByText("+4.84%")).toBeInTheDocument();
    expect(screen.queryByText("₹1,300.00")).not.toBeInTheDocument();
  });

  it("flags a non-live tick so a stale price is never read as live", async () => {
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [item] }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({ status: 200, body: quotes }),
    });
    renderWithProviders(<WatchlistPage />);
    await screen.findByRole("link", { name: "RELIANCE" });

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    act(() =>
      socket.emit({
        type: "tick",
        instrument_id: 7,
        price: "1310.5000",
        change_pct: "4.84",
        ts: "2026-09-30T04:06:00Z",
        mode: "delayed",
        source: "yfinance",
      }),
    );

    expect(screen.getByRole("status")).toHaveTextContent("Delayed");
    expect(screen.getByRole("status")).not.toHaveTextContent("yfinance");
  });

  it("says a closed-market price is at the last close, not merely delayed", async () => {
    // /quotes synthesises a quote from the last daily close when the market is
    // shut (`mode="delayed"`, `source="eod_close"`), and `MAX_CANDLE_AGE` is a
    // year -- so a chip reading "Delayed" over this can be months out while
    // implying a quarter of an hour.
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [item] }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: {
          quotes: [{ ...quotes.quotes[0], mode: "delayed", source: "eod_close" }],
          feed: { ...quotes.feed, state: "off", mode: null, delayed: true, market_open: false },
        },
      }),
    });
    renderWithProviders(<WatchlistPage />);
    await screen.findByRole("link", { name: "RELIANCE" });
    expect(await screen.findByRole("status")).toHaveTextContent("At last close");
    expect(screen.getByRole("status")).not.toHaveTextContent("eod_close");
  });

  it("removes a stock and stops listing it", async () => {
    let items = [item];
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: items }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({ status: 200, body: quotes }),
      "DELETE /api/v1/watchlist/7": () => {
        items = [];
        return { status: 204 };
      },
    });
    renderWithProviders(<WatchlistPage />);
    await userEvent.click(await screen.findByRole("button", { name: /remove RELIANCE/i }));
    await waitFor(() => expect(screen.getByText(/nothing on your watchlist/i)).toBeInTheDocument());
  });

  it("invites the user to add something when the list is empty", async () => {
    mockFetch({ "GET /api/v1/watchlist": () => ({ status: 200, body: [] }) });
    renderWithProviders(<WatchlistPage />);
    await waitFor(() => expect(screen.getByText(/nothing on your watchlist/i)).toBeInTheDocument());
  });

  it("disables only the row being removed, leaving the other rows usable", async () => {
    // One shared mutation drives every row's button, so disabling on
    // `remove.isPending` alone would freeze the whole list while any single
    // row is in flight. The DELETE here never resolves, holding the mutation
    // pending so the other row can be inspected mid-flight.
    // Stubbed directly rather than through mockFetch: its Handler type returns
    // a response synchronously, so there is no way to express "this request
    // never settles" through it.
    const second = { instrument_id: 9, symbol: "TCS", name: "Tata Consultancy Services Ltd" };
    const json = (body: unknown) =>
      new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
        const url = typeof input === "string" ? input : input.toString();
        if (init?.method === "DELETE") return new Promise<Response>(() => {});
        if (url === "/api/v1/watchlist") return Promise.resolve(json([item, second]));
        return Promise.resolve(json(quotes));
      }),
    );
    renderWithProviders(<WatchlistPage />);
    await userEvent.click(await screen.findByRole("button", { name: /remove RELIANCE/i }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /remove RELIANCE/i })).toBeDisabled(),
    );
    expect(screen.getByRole("button", { name: /remove TCS/i })).not.toBeDisabled();
  });

  it("surfaces a failed quotes fetch instead of leaving a column of dashes unexplained", async () => {
    // The list itself loaded, so the rows render -- but every Last and Day
    // change cell in them is a DASH, and an unexplained column of dashes reads
    // as "these stocks have no price" rather than as one failed request.
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [item] }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Quotes are unavailable" } },
      }),
    });
    renderWithProviders(<WatchlistPage />);
    await screen.findByRole("link", { name: "RELIANCE" });
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/quotes are unavailable/i));
  });

  it("says it is loading rather than rendering nothing while the list is in flight", async () => {
    // A request that never resolves. The empty state is correctly withheld (see
    // the two tests below), but withholding everything leaves a bare heading,
    // which reads as an empty list just as plainly.
    vi.stubGlobal("fetch", vi.fn((): Promise<Response> => new Promise(() => {})));
    renderWithProviders(<WatchlistPage />);
    expect(await screen.findByText("Loading…")).toBeInTheDocument();
  });

  it("does not show the empty state while the first load is still pending", async () => {
    // A request that never resolves: mockFetch's handlers are synchronous, so
    // this stubs fetch directly, same as OrderTicket.test.tsx's "slow preview"
    // case. A watchlist request that's merely slow must not flash "nothing on
    // your watchlist" at a user who has stocks on it.
    vi.stubGlobal("fetch", vi.fn((): Promise<Response> => new Promise(() => {})));
    renderWithProviders(<WatchlistPage />);
    await waitFor(() => expect(screen.getByRole("heading", { name: "Watchlist" })).toBeInTheDocument());
    expect(screen.queryByText(/nothing on your watchlist/i)).not.toBeInTheDocument();
  });

  it("does not show the empty state when a first load is paused offline", () => {
    // The test above cannot tell `isPending` from `isLoading`: a request that
    // hangs is genuinely *fetching*, so both flags are true and either guard
    // passes it. Only a **paused** load separates them -- offline, nothing is
    // in flight, so `isFetching` is false and therefore `isLoading` is false
    // too, while `data` is still undefined. That is the state where a guard on
    // `isLoading` would flash "nothing on your watchlist" at a user who has
    // stocks on it. Same pattern and same reason as
    // PortfolioSwitcher.test.tsx's paused-first-load case.
    mockFetch({ "GET /api/v1/watchlist": () => ({ status: 200, body: [item] }) });
    onlineManager.setOnline(false);
    try {
      renderWithProviders(<WatchlistPage />);
      expect(screen.getByRole("heading", { name: "Watchlist" })).toBeInTheDocument();
      expect(screen.queryByText(/nothing on your watchlist/i)).not.toBeInTheDocument();
    } finally {
      // Unmount before reconnecting so the resumed fetch cannot land on a
      // mounted tree, and restore the flag either way so later tests are not
      // left offline.
      cleanup();
      onlineManager.setOnline(true);
    }
  });

  it("surfaces a failed watchlist load", async () => {
    mockFetch({
      "GET /api/v1/watchlist": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Watchlist is unavailable" } },
      }),
    });
    renderWithProviders(<WatchlistPage />);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/watchlist is unavailable/i));
  });

  it("surfaces a failed removal", async () => {
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [item] }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({ status: 200, body: quotes }),
      "DELETE /api/v1/watchlist/7": () => ({
        status: 404,
        body: { error: { code: "instrument_not_found", message: "Not on your watchlist" } },
      }),
    });
    renderWithProviders(<WatchlistPage />);
    await userEvent.click(await screen.findByRole("button", { name: /remove RELIANCE/i }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/not on your watchlist/i));
  });
});

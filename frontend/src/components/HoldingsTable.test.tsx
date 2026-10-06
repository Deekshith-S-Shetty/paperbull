import { act, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "../test/renderApp";
import { FakeSocket, mockWebSocket } from "../test/socketMock";
import { HoldingsTable } from "./HoldingsTable";

const held = {
  instrument_id: 7,
  symbol: "RELIANCE",
  qty: "10.00000000",
  avg_cost: "1250.6500",
  realised_pnl: "0.00",
  last_price: "1300.0000",
  market_value: "13000.00",
  unrealised_pnl: "493.50",
  data_quality: "live",
  is_suspended: false,
  opened_at: "2026-09-30T04:05:00Z",
};

// HoldingsTable subscribes to live ticks via useLiveTicks, which opens a real
// WebSocket on mount. This Node runtime actually ships a global WebSocket
// (jsdom itself does not, but that's not what's in play here), so skipping
// the mock wouldn't fail loudly -- it would quietly open a real connection to
// a server that isn't running, which is slow, flaky, and can leak a socket
// across tests. Every test needs the fake one in place before render, exactly
// as LivePrice.test.tsx does; src/test/setup.ts also installs a throwing
// default between tests as a backstop for a forgotten mockWebSocket() call.
afterEach(() => vi.unstubAllGlobals());

describe("HoldingsTable", () => {
  it("shows a holding's quantity, cost and value", () => {
    mockWebSocket();
    renderWithProviders(<HoldingsTable holdings={[held]} />);
    const row = screen.getByRole("row", { name: /RELIANCE/ });
    expect(row).toHaveTextContent("10");
    expect(row).toHaveTextContent("₹1,250.65");
    expect(row).toHaveTextContent("₹13,000.00");
  });

  it("marks an unrealised gain as a gain", () => {
    mockWebSocket();
    renderWithProviders(<HoldingsTable holdings={[held]} />);
    expect(screen.getByText("+₹493.50")).toBeInTheDocument();
  });

  it("marks an unrealised loss as a loss", () => {
    mockWebSocket();
    renderWithProviders(
      <HoldingsTable holdings={[{ ...held, unrealised_pnl: "-120.25" }]} />,
    );
    expect(screen.getByText("−₹120.25")).toBeInTheDocument();
  });

  it("shows dashes rather than zero when no price is known", () => {
    mockWebSocket();
    renderWithProviders(
      <HoldingsTable
        holdings={[
          // realised_pnl is deliberately non-zero here: it is booked, unrelated
          // to the current price, and a real zero there would legitimately
          // render "₹0.00" -- this test is only about the three cells that are
          // null together when no price is known at all.
          { ...held, last_price: null, market_value: null, unrealised_pnl: null, data_quality: null, realised_pnl: "15.00" },
        ]}
      />,
    );
    const row = screen.getByRole("row", { name: /RELIANCE/ });
    expect(row).toHaveTextContent("—");
    expect(row).not.toHaveTextContent("₹0.00");
  });

  it("flags a delayed price so a stale number is never read as live", () => {
    mockWebSocket();
    renderWithProviders(
      <HoldingsTable holdings={[{ ...held, data_quality: "delayed" }]} />,
    );
    expect(screen.getByText("Delayed")).toBeInTheDocument();
  });

  it("says which kind of stale a tick's price is, rather than printing its source token", () => {
    mockWebSocket();
    renderWithProviders(<HoldingsTable holdings={[held]} />);

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    // A replayed tick: honest about being a replay, and the word must say so
    // rather than reading as a feed running a few minutes behind.
    act(() =>
      socket.emit({
        type: "tick",
        instrument_id: 7,
        price: "1400.00",
        change_pct: "1.20",
        ts: "2026-09-30T10:00:00Z",
        mode: "delayed",
        source: "replay",
      }),
    );

    const row = screen.getByRole("row", { name: /RELIANCE/ });
    expect(within(row).getByRole("status")).toHaveTextContent("Replay");
    expect(row).not.toHaveTextContent("replay");
  });

  it("says a position is suspended, rather than leaving the user to discover it by selling", () => {
    // Spec Section 4.5: validation refuses a sell on a suspended instrument and
    // the position stays valued at its last known price. Before this the browser
    // never said so, so the only way to find out was to try to sell.
    mockWebSocket();
    renderWithProviders(<HoldingsTable holdings={[{ ...held, is_suspended: true }]} />);
    const row = screen.getByRole("row", { name: /RELIANCE/ });
    expect(within(row).getByRole("status")).toHaveTextContent("Suspended");
  });

  it("says nothing about suspension for an ordinary tradeable holding", () => {
    mockWebSocket();
    renderWithProviders(<HoldingsTable holdings={[held]} />); // held.is_suspended === false
    expect(screen.queryByText(/suspended/i)).not.toBeInTheDocument();
  });

  it("links a symbol to its stock page", () => {
    mockWebSocket();
    renderWithProviders(<HoldingsTable holdings={[held]} />);
    expect(screen.getByRole("link", { name: "RELIANCE" })).toHaveAttribute(
      "href",
      "/stocks/7",
    );
  });

  it("says so plainly when nothing is held", () => {
    mockWebSocket();
    renderWithProviders(<HoldingsTable holdings={[]} />);
    expect(screen.getByText(/no holdings yet/i)).toBeInTheDocument();
  });

  it("truncates to the limit the dashboard asks for", () => {
    mockWebSocket();
    const many = [1, 2, 3, 4].map((n) => ({ ...held, instrument_id: n, symbol: `SYM${n}` }));
    renderWithProviders(<HoldingsTable holdings={many} limit={2} />);
    expect(screen.getAllByRole("row")).toHaveLength(3); // header + 2
  });

  it("layers a live tick over the server's figures, recomputed from the holding's own avg cost and qty", () => {
    mockWebSocket();
    // The row starts out saying "live" per data_quality, but the tick that
    // actually arrives says "delayed" -- if a regression ever let the row's
    // stale data_quality win instead of the tick's own mode, this would still
    // render "live" over a price that the feed itself says is not, which is
    // exactly the lie the marker exists to prevent.
    renderWithProviders(<HoldingsTable holdings={[{ ...held, data_quality: "live" }]} />);

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    act(() =>
      socket.emit({
        type: "tick",
        instrument_id: 7,
        price: "1400.00",
        change_pct: "1.20",
        ts: "2026-09-30T10:00:00Z",
        mode: "delayed",
        source: "yfinance",
      }),
    );

    const row = screen.getByRole("row", { name: /RELIANCE/ });
    // The tick's price replaces the server's last_price...
    expect(row).toHaveTextContent("₹1,400.00");
    // ...and market value / unrealised P&L are recomputed from THAT price
    // with the holding's own avg_cost (1250.65) and qty (10) -- never the
    // server's now-stale market_value (13000.00) or unrealised_pnl (493.50).
    expect(row).toHaveTextContent("₹14,000.00"); // 1400.00 * 10
    expect(screen.getByText("+₹1,493.50")).toBeInTheDocument(); // (1400.00 - 1250.65) * 10
    // The marker follows the tick's mode, not the row's own data_quality.
    expect(within(row).getByRole("status")).toHaveTextContent("Delayed");
    expect(row).not.toHaveTextContent(/\blive\b/i);
  });

  it("shows no quality marker at all for a holding whose price is actually live", () => {
    mockWebSocket();
    renderWithProviders(<HoldingsTable holdings={[held]} />); // held.data_quality === "live"
    const row = screen.getByRole("row", { name: /RELIANCE/ });
    // Not just "doesn't say delayed" -- no badge element exists for this row
    // at all, so a regression that swapped the wording (e.g. to "stale")
    // can't slip past this the way a text-only assertion would.
    expect(within(row).queryByRole("status")).not.toBeInTheDocument();
  });
});

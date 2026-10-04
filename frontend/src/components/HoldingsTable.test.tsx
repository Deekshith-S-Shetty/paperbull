import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "../test/renderApp";
import { mockWebSocket } from "../test/socketMock";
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
  opened_at: "2026-09-30T04:05:00Z",
};

// HoldingsTable subscribes to live ticks via useLiveTicks, which opens a real
// WebSocket -- jsdom has none, so every test needs the fake one in place
// before render, exactly as LivePrice.test.tsx does.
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
    expect(screen.getByText(/delayed/i)).toBeInTheDocument();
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
});

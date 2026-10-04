import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { PortfolioProvider, usePortfolio } from "./PortfolioContext";

function Probe() {
  const { selected, portfolios, isLoading } = usePortfolio();
  if (isLoading) return <p>loading</p>;
  return (
    <div>
      <span data-testid="selected">{selected?.name ?? "none"}</span>
      <span data-testid="count">{portfolios.length}</span>
    </div>
  );
}

function renderProbe() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PortfolioProvider>
        <Probe />
      </PortfolioProvider>
    </QueryClientProvider>,
  );
}

const active = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "1000000.00",
  created_at: "2026-09-30T10:00:00Z",
};
const archived = { ...active, id: 3, name: "Old", status: "archived" };

beforeEach(() => localStorage.clear());
afterEach(() => vi.unstubAllGlobals());

describe("PortfolioProvider", () => {
  it("selects the only active portfolio when nothing is remembered", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
  });

  it("prefers an active portfolio over an archived one", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [archived, active] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
    expect(screen.getByTestId("count")).toHaveTextContent("2");
  });

  it("restores a remembered selection", async () => {
    localStorage.setItem("pb_portfolio", "3");
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active, archived] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Old"));
  });

  it("falls back when the remembered portfolio is gone", async () => {
    localStorage.setItem("pb_portfolio", "999");
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
  });

  it("selects nothing when the user has no portfolios yet", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("none"));
  });

  it("survives localStorage throwing, as in a private window", async () => {
    const getItem = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("denied");
    });
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
    getItem.mockRestore();
  });
});

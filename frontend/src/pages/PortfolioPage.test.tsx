import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockDelayedFetch, mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { mockWebSocket } from "../test/socketMock";
import { PortfolioPage } from "./PortfolioPage";

// Mirrors EquityCurve.test.tsx's own mock of lightweight-charts, and
// DashboardPage.test.tsx's copy of it: this page test does not re-prove how
// the chart draws, only that the Portfolio screen actually mounts
// <EquityCurve/> -- the curve this screen never had before Task 11.
// Distinguished by `title`, not call order, for the same reason as both.
const chart = vi.hoisted(() => {
  const portfolioSeries = { setData: vi.fn() };
  const benchmarkSeries = { setData: vi.fn() };
  const api = {
    addSeries: vi.fn((_kind: string, options?: { title?: string }) =>
      options?.title === "Nifty 50" ? benchmarkSeries : portfolioSeries,
    ),
    timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
    remove: vi.fn(),
  };
  return { api, portfolioSeries, benchmarkSeries };
});

vi.mock("lightweight-charts", () => ({
  createChart: vi.fn(() => chart.api),
  LineSeries: "LineSeries",
}));

const portfolio = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "987340.86",
  created_at: "2026-09-30T10:00:00Z",
};

const holding = {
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

// A second, unrelated active portfolio. Without one, the context's own
// fallback ("the first active portfolio, else whatever exists") would land
// on the freshly created portfolio by coincidence whenever it is the only
// active one left -- masking a PortfolioPage that forgot to select it. With
// two active portfolios in play, landing on the right *one* is only possible
// if PortfolioPage's reset handler actually calls select(fresh.id).
const other = {
  id: 20,
  name: "Side",
  kind: "user",
  status: "active",
  starting_capital: "500000.00",
  cash: "500000.00",
  created_at: "2026-09-29T10:00:00Z",
};

const fill = {
  order_id: 11,
  qty: "10.00000000",
  price: "1250.6500",
  charges: { stt: "12.51", exchange_txn: "0.37", gst: "0.07", stamp_duty: "1.88", dp: "0.00" },
  charges_total: "14.83",
  data_quality: "live",
  filled_at: "2026-09-30T04:05:00Z",
};

// One snapshot, indexed to exactly 100 -- enough for EquityCurve to draw a
// real point rather than show its "no snapshots yet" message, without this
// file re-deriving the indexing behaviour that EquityCurve.test.tsx already
// owns.
const snapshots = { points: [{ date: "2026-10-12", cash: "987340.86", invested: "13000.00", total_value: "1000340.86", realised_pnl: "0.00", unrealised_pnl: "493.50", indexed: "100.0000" }], benchmark: [] };

function routes(overrides: Record<string, () => { status: number; body?: unknown }> = {}) {
  return mockFetch({
    "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
    "GET /api/v1/portfolios/7": () => ({ status: 200, body: portfolio }),
    "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding] }),
    "GET /api/v1/portfolios/7/fills": () => ({ status: 200, body: [fill] }),
    "GET /api/v1/portfolios/7/snapshots": () => ({ status: 200, body: snapshots }),
    ...overrides,
  });
}

// Walks from a summary tile's own <dt> to the <dd> beside it. "Unrealised" and
// "Realised" also head HoldingsTable's own columns, and "Holdings value"
// repeats a figure that table already prints, so an assertion that merely
// looks for the text anywhere on the page is satisfied by the child component
// and says nothing about the tile. Same approach as DashboardPage.test.tsx.
function tile(label: string): Element {
  const dt = screen.getAllByText(label).find((el) => el.tagName === "DT");
  const dd = dt?.nextElementSibling;
  if (!dd) throw new Error(`no <dd> beside the "${label}" <dt>`);
  return dd;
}

// The section a given heading owns, so an alert can be pinned to the part of
// the screen it is about rather than to the page as a whole.
function section(heading: HTMLElement): HTMLElement {
  const found = heading.closest(".space-y-2");
  if (!(found instanceof HTMLElement)) throw new Error("section not found");
  return found;
}

afterEach(() => vi.unstubAllGlobals());

describe("PortfolioPage", () => {
  it("shows cash as the API reports it", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("₹9,87,340.86")).toBeInTheDocument());
  });

  it("totals the portfolio as cash plus the market value of what is held", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    // 987,340.86 + 13,000.00
    await waitFor(() => expect(screen.getByText("₹10,00,340.86")).toBeInTheDocument());
  });

  it("pins every summary tile to its own figure, not to the holdings table's columns", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(tile("Total value")).toHaveTextContent("₹10,00,340.86"));
    // "Holdings value", not "Invested": the figure is the market value of the
    // positions, which is what makes it add to cash to give Total value.
    expect(tile("Holdings value")).toHaveTextContent("₹13,000.00");
    expect(tile("Cash")).toHaveTextContent("₹9,87,340.86");
    expect(tile("Unrealised")).toHaveTextContent("+₹493.50");
    expect(tile("Realised")).toHaveTextContent("₹0.00");
  });

  it("lists the holdings", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
  });

  it("shows each fill's charges", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("₹14.83")).toBeInTheDocument());
  });

  // A suspended instrument with no print at all is the one case this still
  // happens, now that the backend falls back to the last daily close whenever
  // the market is shut -- rare enough that nobody would notice a regression
  // that quietly started treating a missing price as zero. Pinned here at the
  // page level (lib/valuation.test.ts pins the arithmetic itself).
  it("excludes an unpriced holding from the total and says how many are unpriced", async () => {
    mockWebSocket();
    const unpriced = {
      ...holding,
      instrument_id: 8,
      symbol: "SUSPENDED",
      last_price: null,
      market_value: null,
      unrealised_pnl: null,
      data_quality: null,
      realised_pnl: "15.00",
    };
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding, unpriced] }),
    });
    renderWithPortfolio(<PortfolioPage />);
    // Same total as with the priced holding alone: the unpriced one adds nothing.
    await waitFor(() => expect(screen.getByText("₹10,00,340.86")).toBeInTheDocument());
    expect(screen.getByText(/1 position has no known price/i)).toBeInTheDocument();
    // Its booked realised P&L is still counted even though it has no price.
    // Asserted on the summary tile specifically: HoldingsTable's own Realised
    // column prints the same +₹15.00 straight from the holding, so looking for
    // the text anywhere on the page would pass even with the tile's own <dd>
    // replaced by a literal.
    expect(tile("Realised")).toHaveTextContent("+₹15.00");
  });

  it("mounts the equity curve, which this screen never had before", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    expect(await screen.findByRole("heading", { name: "Equity curve" })).toBeInTheDocument();
    // The chart actually drew the server's indexed figure -- not just a
    // heading sitting over nothing. A page that forgot to mount
    // <EquityCurve/> would never call this, no matter what text is nearby.
    await waitFor(() =>
      expect(chart.portfolioSeries.setData).toHaveBeenCalledWith([{ time: "2026-10-12", value: 100 }]),
    );
  });

  it("asks before resetting and says what reset does", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    expect(screen.getByText(/archived/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^reset portfolio$/i })).toBeInTheDocument();
  });

  it("resets only after the confirmation is accepted, landing on the freshly created portfolio", async () => {
    mockWebSocket();
    const fresh = { ...portfolio, id: 8, cash: "1000000.00" };
    // Starts with two active portfolios (7 and 20). A real reset leaves 20
    // untouched, archives 7 in place, and adds 8 -- exactly what
    // list_portfolios would report afterwards.
    let list: unknown[] = [portfolio, other];
    const fetchMock = mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: list }),
      "GET /api/v1/portfolios/7": () => ({ status: 200, body: portfolio }),
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding] }),
      "GET /api/v1/portfolios/7/fills": () => ({ status: 200, body: [fill] }),
      "GET /api/v1/portfolios/7/snapshots": () => ({ status: 200, body: snapshots }),
      "GET /api/v1/portfolios/8": () => ({ status: 200, body: fresh }),
      "GET /api/v1/portfolios/8/holdings": () => ({ status: 200, body: [] }),
      "GET /api/v1/portfolios/8/fills": () => ({ status: 200, body: [] }),
      "GET /api/v1/portfolios/8/snapshots": () => ({ status: 200, body: { points: [], benchmark: [] } }),
      "GET /api/v1/portfolios/20": () => ({ status: 200, body: other }),
      "GET /api/v1/portfolios/20/holdings": () => ({ status: 200, body: [] }),
      "GET /api/v1/portfolios/20/fills": () => ({ status: 200, body: [] }),
      "POST /api/v1/portfolios/7/reset": () => {
        // "Side" (20) is deliberately listed before the fresh portfolio (8):
        // a page that merely fell back to "the first active portfolio"
        // instead of selecting the new one by id would land on 20, not 8.
        list = [{ ...portfolio, status: "archived" }, other, fresh];
        return { status: 201, body: fresh };
      },
    });
    renderWithPortfolio(<PortfolioPage />);
    await screen.findByRole("link", { name: "RELIANCE" }); // starts on portfolio 7
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    await userEvent.click(screen.getByRole("button", { name: /^reset portfolio$/i }));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith("/api/v1/portfolios/7/reset", expect.anything()),
    );
    // Specifically the new portfolio's own detail endpoint: not staying on
    // the now-archived 7, and not sliding onto the other pre-existing active
    // portfolio (20) either.
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith("/api/v1/portfolios/8", expect.anything()),
    );
    // Fresh portfolio has no holdings, so Total value and Cash both read
    // ₹10,00,000.00. Pinned to the Total value tile rather than counting
    // matches anywhere on the page, which the Cash tile alone would satisfy.
    await waitFor(() => expect(tile("Total value")).toHaveTextContent("₹10,00,000.00"));
  });

  it("surfaces a refused reset rather than failing silently", async () => {
    mockWebSocket();
    routes({
      "POST /api/v1/portfolios/7/reset": () => ({
        status: 409,
        body: {
          error: { code: "portfolio_already_archived", message: "This portfolio is already archived" },
        },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    await userEvent.click(screen.getByRole("button", { name: /^reset portfolio$/i }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/already archived/i));
  });

  it("says the portfolio list failed instead of inviting the user to create another one", async () => {
    // The list failing is a different branch from one portfolio's fetch
    // failing, and it is the dangerous one: without its own guard this falls
    // through to "Create a portfolio…", handing a user who already has
    // portfolios a button that makes a real duplicate. Same failure the
    // Dashboard, the order ticket and the PortfolioSwitcher each guard against.
    mockWebSocket();
    mockFetch({
      "GET /api/v1/portfolios": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Portfolios are unavailable" } },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(/could not load your portfolios/i),
    );
    expect(screen.queryByText(/create a portfolio/i)).not.toBeInTheDocument();
  });

  it("surfaces a failed portfolio fetch rather than claiming to be loading forever", async () => {
    mockWebSocket();
    routes({
      "GET /api/v1/portfolios/7": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "The trading service is unavailable" } },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/unavailable/i));
    // Not an alert sitting beside the figures: there is no portfolio to value
    // them against, so they never appear -- and neither does "Loading…", which
    // would be a lie about a request that has already settled.
    expect(screen.queryByText("Total value")).not.toBeInTheDocument();
    expect(screen.queryByText("Loading…")).not.toBeInTheDocument();
  });

  it("never shows the cash-only figure in the Total value tile while holdings are still loading", async () => {
    mockWebSocket();
    mockDelayedFetch(
      {
        "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
        "GET /api/v1/portfolios/7": () => ({ status: 200, body: portfolio }),
        "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding] }),
        "GET /api/v1/portfolios/7/fills": () => ({ status: 200, body: [fill] }),
        "GET /api/v1/portfolios/7/snapshots": () => ({ status: 200, body: snapshots }),
      },
      "GET /api/v1/portfolios/7/holdings",
      50,
    );
    renderWithPortfolio(<PortfolioPage />);

    // The portfolio (and its cash figure) resolves well before holdings do.
    // Cash's own tile legitimately reads ₹9,87,340.86, so this has to be
    // checked against the Total value tile specifically.
    await screen.findByText("Total value");
    expect(tile("Total value")).not.toHaveTextContent("₹9,87,340.86");

    // Once holdings land, the real total takes over.
    await waitFor(() => expect(tile("Total value")).toHaveTextContent("₹10,00,340.86"));
  });

  it("carries an alert beside the figures when holdings fail, with no derived tile reading as zero", async () => {
    mockWebSocket();
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Holdings are unavailable" } },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);

    const dt = await screen.findByText("Total value");
    const dl = dt.closest("dl");
    if (dl === null) throw new Error("figures dl not found");
    await waitFor(() => expect(dl.nextElementSibling).toHaveAttribute("role", "alert"));
    expect(dl.nextElementSibling).toHaveTextContent(/unavailable/i);
    // A failed fetch is not a zero-holdings portfolio -- none of the four
    // tiles that need holdings may settle on a confident ₹0.00.
    expect(screen.queryByText("₹0.00")).not.toBeInTheDocument();
    expect(screen.queryByText(/no holdings yet/i)).not.toBeInTheDocument();
  });

  it("still shows cash when holdings have failed, since cash doesn't depend on them", async () => {
    mockWebSocket();
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Holdings are unavailable" } },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(tile("Cash")).toHaveTextContent("₹9,87,340.86"));
  });

  it("surfaces a failed holdings fetch under Holdings", async () => {
    mockWebSocket();
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Holdings are unavailable" } },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    const holdingsSection = section(await screen.findByRole("heading", { name: "Holdings" }));
    await waitFor(() =>
      expect(within(holdingsSection).getByRole("alert")).toHaveTextContent(/unavailable/i),
    );
  });

  it("surfaces a failed fills fetch under Fills instead of saying there are none", async () => {
    mockWebSocket();
    routes({
      "GET /api/v1/portfolios/7/fills": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Fills are unavailable" } },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    const fillsSection = section(await screen.findByRole("heading", { name: "Fills" }));
    await waitFor(() =>
      expect(within(fillsSection).getByRole("alert")).toHaveTextContent(/unavailable/i),
    );
    expect(screen.queryByText(/no fills yet/i)).not.toBeInTheDocument();
  });

  it("says the holdings section is loading, never that there are none, while it is pending", async () => {
    // The error branch has its own test above, and that one passes whether or
    // not the *pending* branch is right -- so reverting this section to
    // `holdings.data ?? []` while keeping the isError arm went uncaught. In
    // that state HoldingsTable prints its own empty state, "No holdings yet --
    // place an order to get started", from a request still in flight: one of
    // the five confident falsehoods this screen's Critical was about.
    // Only the holdings request hangs. Hanging everything would leave
    // `portfolio.data` undefined too, and the screen's own early return means
    // there would be no Holdings heading to look inside -- the test would pass
    // for the wrong reason. mockFetch's Handler type resolves synchronously, so
    // a selective stub has to go through fetch directly.
    mockWebSocket();
    const json = (body: unknown) =>
      new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL): Promise<Response> => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/holdings")) return new Promise<Response>(() => {});
        if (url === "/api/v1/portfolios") return Promise.resolve(json([portfolio]));
        if (url === "/api/v1/portfolios/7") return Promise.resolve(json(portfolio));
        return Promise.resolve(json([fill]));
      }),
    );
    renderWithPortfolio(<PortfolioPage />);
    const holdingsSection = section(await screen.findByRole("heading", { name: "Holdings" }));
    expect(within(holdingsSection).getByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByText(/no holdings yet/i)).not.toBeInTheDocument();
  });
});

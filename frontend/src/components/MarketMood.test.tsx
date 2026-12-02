import { screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { MarketMood } from "./MarketMood";

afterEach(() => vi.unstubAllGlobals());

// A `MoodComponentOut`, by hand -- `value`/`percentile`/`adjusted` are filled
// in with plausible literals even where the test below never reads them,
// because the real wire shape always carries them.
function component(key: string, label: string, contribution: string, weight = "0.2000") {
  return {
    key,
    label,
    value: "1.0000",
    percentile: "0.9000",
    adjusted: "0.9000",
    weight,
    contribution,
    status: "scored",
  };
}

function scoreBody(overrides: Record<string, unknown> = {}) {
  return {
    trade_date: "2026-09-11",
    score: "61.38",
    regime: "risk_on",
    regime_label: "Risk-on",
    null_reason: null,
    weights_version: "2022-01-03",
    top: [],
    components: [],
    ...overrides,
  };
}

describe("MarketMood", () => {
  it("renders the latest points with direction", async () => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: {
          as_of: "2026-09-11",
          points: [
            { key: "index:nifty_50", label: "Nifty 50", value: "23358.900000", change_pct: "0.45", trade_date: "2026-09-11" },
            { key: "india_vix", label: "India VIX", value: "12.290000", change_pct: "-3.10", trade_date: "2026-09-11" },
          ],
        },
      }),
    });
    renderWithProviders(<MarketMood />);
    const nifty = await screen.findByTestId("mood-index:nifty_50");
    expect(nifty).toHaveTextContent("Nifty 50");
    expect(nifty).toHaveTextContent("23,358.90");
    expect(nifty).toHaveTextContent("+0.45%");
    // U+2212 and not a hyphen, the same minus every other fall in the app
    // uses -- this component is rendered directly above the Dashboard tiles.
    expect(screen.getByTestId("mood-india_vix")).toHaveTextContent("−3.10%");
  });

  it("stays quiet when there is no data", async () => {
    mockFetch({ "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }) });
    renderWithProviders(<MarketMood />);
    // Waited for, not asserted after the heading: the heading is in the very
    // first synchronous render, so `findByText("Market mood")` resolves before
    // the mood request has settled and whatever follows it races. That race was
    // invisible while an unresolved query rendered the empty state anyway.
    expect(await screen.findByText(/no market data yet/i)).toBeInTheDocument();
  });

  it("does not claim the daily jobs have not run while the request is still in flight", async () => {
    // A request that never resolves -- mockFetch's handlers are synchronous, so
    // this stubs fetch directly. "The daily jobs have not run" is a statement
    // about the server, and an unanswered request is not evidence for it.
    vi.stubGlobal("fetch", vi.fn((): Promise<Response> => new Promise(() => {})));
    renderWithProviders(<MarketMood />);
    expect(await screen.findByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByText(/daily jobs have not run/i)).not.toBeInTheDocument();
  });

  it("does not claim the daily jobs have not run when the request failed", async () => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Market mood is unavailable" } },
      }),
    });
    renderWithProviders(<MarketMood />);
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(/market mood is unavailable/i),
    );
    expect(screen.queryByText(/daily jobs have not run/i)).not.toBeInTheDocument();
  });

  it("renders the score, badge and top contributors in the server's order, never resorted", async () => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: {
          as_of: "2026-09-11",
          points: [
            { key: "index:nifty_50", label: "Nifty 50", value: "23358.900000", change_pct: "0.45", trade_date: "2026-09-11" },
          ],
          score: scoreBody({
            // Deliberately NOT ordered by |contribution| (2.00 < 4.10 < 8.20) --
            // the server has already ranked `top` by magnitude; this fixture
            // proves the client renders that order rather than deriving its own.
            top: [
              component("pcr", "Nifty put-call ratio", "-2.00"),
              component("vix_level", "India VIX level", "-8.20"),
              component("fii_5d", "FII net flow, 5-session sum", "4.10"),
            ],
          }),
        },
      }),
    });
    renderWithProviders(<MarketMood />);
    expect(await screen.findByTestId("mood-score-value")).toHaveTextContent("61.38");
    expect(screen.getByTestId("mood-score-badge")).toHaveTextContent("Risk-on");

    const rows = screen.getAllByTestId(/^mood-top-/);
    expect(rows.map((r) => r.getAttribute("data-testid"))).toEqual([
      "mood-top-pcr",
      "mood-top-vix_level",
      "mood-top-fii_5d",
    ]);
    // U+2212, not a hyphen -- the same minus every other fall in the app uses.
    expect(rows[0]).toHaveTextContent("−2.00");
    expect(rows[1]).toHaveTextContent("−8.20");
    expect(rows[2]).toHaveTextContent("+4.10");
  });

  it("renders the score string exactly as sent, with no reformatting or rounding", async () => {
    // 3 decimal places -- Number(score).toFixed(2) or similar would silently
    // drop the server's own trailing digit.
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: {
          as_of: "2026-09-11",
          points: [],
          score: scoreBody({ score: "19.380", regime: "neutral", regime_label: "Neutral" }),
        },
      }),
    });
    renderWithProviders(<MarketMood />);
    expect(await screen.findByTestId("mood-score-value")).toHaveTextContent("19.380");
  });

  it.each([
    ["risk_off", "Risk-off", "bg-rose-100"],
    ["neutral", "Neutral", "bg-slate-100"],
    ["risk_on", "Risk-on", "bg-emerald-100"],
  ])("gives the %s regime its own badge text and colour", async (regime, label, klass) => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: { as_of: "2026-09-11", points: [], score: scoreBody({ regime, regime_label: label }) },
      }),
    });
    renderWithProviders(<MarketMood />);
    const badge = await screen.findByTestId("mood-score-badge");
    expect(badge).toHaveTextContent(label);
    expect(badge.className).toContain(klass);
  });

  it.each([
    ["warming_up", /gathering history/i, [/no fitted weights/i, /significant enough to weight/i, /too few components/i]],
    ["no_weights", /no fitted weights/i, [/gathering history/i, /significant enough to weight/i, /too few components/i]],
    [
      "all_unweighted",
      /significant enough to weight/i,
      [/gathering history/i, /no fitted weights/i, /too few components/i],
    ],
    [
      "insufficient_coverage",
      /too few components/i,
      [/gathering history/i, /no fitted weights/i, /significant enough to weight/i],
    ],
  ])("renders the %s null reason in its own words", async (reason, expected, others) => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: {
          as_of: "2026-09-11",
          points: [],
          score: scoreBody({ score: null, regime: null, regime_label: null, null_reason: reason, top: [] }),
        },
      }),
    });
    renderWithProviders(<MarketMood />);
    expect(await screen.findByText(expected)).toBeInTheDocument();
    // Not just "its own sentence is present" -- "the other three are absent",
    // which is what a mapping collapsed onto one shared sentence would fail.
    for (const other of others) {
      expect(screen.queryByText(other)).not.toBeInTheDocument();
    }
  });

  it("renders a reason the client does not know yet as a visible sentence, never blank", async () => {
    // A null_reason added on the server after this build must still explain
    // the missing score, naming the code, rather than leaving an empty card.
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: {
          as_of: "2026-09-11",
          points: [],
          score: scoreBody({ score: null, regime: null, regime_label: null, null_reason: "some_future_code_v2", top: [] }),
        },
      }),
    });
    renderWithProviders(<MarketMood />);
    expect(await screen.findByText(/unavailable \(some_future_code_v2\)/i)).toBeInTheDocument();
  });

  it("renders the tiles and a not-computed-yet line when score is null (nothing computed yet)", async () => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: {
          as_of: "2026-09-11",
          points: [
            { key: "index:nifty_50", label: "Nifty 50", value: "23358.900000", change_pct: "0.45", trade_date: "2026-09-11" },
          ],
          score: null,
        },
      }),
    });
    renderWithProviders(<MarketMood />);
    expect(await screen.findByTestId("mood-index:nifty_50")).toBeInTheDocument();
    expect(screen.getByText(/not computed yet/i)).toBeInTheDocument();
    // Narrower than the tile's own empty-state claim -- must never be
    // conflated with "the daily jobs have not run".
    expect(screen.queryByText(/daily jobs have not run/i)).not.toBeInTheDocument();
  });

  it("shows a stale score's own date, so yesterday's score never reads as today's", async () => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: {
          as_of: "2026-09-12",
          points: [
            { key: "index:nifty_50", label: "Nifty 50", value: "23400.000000", change_pct: "0.10", trade_date: "2026-09-12" },
          ],
          score: scoreBody({ trade_date: "2026-09-10" }),
        },
      }),
    });
    renderWithProviders(<MarketMood />);
    expect(await screen.findByTestId("mood-score-date")).toHaveTextContent("2026-09-10");
    // The tile's own as-of date is still the newer one, right beside it --
    // the two dates must never collapse into one.
    expect(screen.getByText("as of 2026-09-12")).toBeInTheDocument();
  });
});

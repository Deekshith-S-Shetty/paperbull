import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { ArenaExtended, ArenaRow } from "../api/types";
import { ArenaLeaderboard } from "./ArenaLeaderboard";

// A minimal, fully-specified row -- every test overrides only the fields it
// cares about, so a field this suite never mentions still has a value no
// assertion can accidentally depend on by coincidence.
function row(overrides: Partial<ArenaRow>): ArenaRow {
  return {
    code: "entrant",
    name: "Entrant",
    horizon: "positional",
    is_benchmark: false,
    rank: 1,
    cagr: "0.1000000000",
    return_since_launch: null,
    max_drawdown: "0.1500000000",
    recovery_days: 10,
    recovered: true,
    volatility: "0.2000000000",
    sharpe: "1.0000000000",
    turnover: "1.0000000000",
    cost_drag: "0.0100000000",
    trades: 5,
    constraint_met: true,
    is_champion: false,
    champion_since: null,
    holds_cash: false,
    live_months: 0,
    ...overrides,
  };
}

describe("ArenaLeaderboard", () => {
  it("renders rows in exactly the order the server sent them, never re-sorted by CAGR", () => {
    // The server's own order here is deliberately the opposite of CAGR
    // order -- a client-side `.sort()` by CAGR would put "high" first.
    const rows = [
      row({ code: "low", name: "Low CAGR", cagr: "0.0100000000" }),
      row({ code: "high", name: "High CAGR", cagr: "0.5000000000" }),
    ];
    render(<ArenaLeaderboard rows={rows} extended={null} />);

    const bodyRows = screen.getAllByRole("row").slice(1); // drop the header row
    expect(within(bodyRows[0]).getByText("Low CAGR")).toBeInTheDocument();
    expect(within(bodyRows[1]).getByText("High CAGR")).toBeInTheDocument();
  });

  it("renders the constraint badge from constraint_met alone, never a client comparison against 25%", () => {
    // 24% is under the spec's 25% drawdown limit, but the server says this
    // entrant failed its constraint anyway (a different rule may have
    // decided it, e.g. the worse-of-two-windows gate) -- a client that
    // recomputed from `max_drawdown` would wrongly show "Meets limit".
    const overLimitButUnder25 = row({
      code: "a",
      constraint_met: false,
      max_drawdown: "0.2400000000",
    });
    // And the reverse: 30% is over 25%, but the server says this one met
    // its constraint -- proving the badge never recomputes in either
    // direction.
    const under25LimitButMet = row({
      code: "b",
      constraint_met: true,
      max_drawdown: "0.3000000000",
    });
    render(<ArenaLeaderboard rows={[overLimitButUnder25, under25LimitButMet]} extended={null} />);

    expect(within(screen.getByTestId("arena-row-a")).getByText("Over limit")).toBeInTheDocument();
    expect(within(screen.getByTestId("arena-row-b")).getByText("Meets limit")).toBeInTheDocument();
  });

  it("shows the champion marker with its since date, read from is_champion/champion_since", () => {
    const champion = row({ code: "c", is_champion: true, champion_since: "2026-01-15", holds_cash: false });
    const notChampion = row({ code: "d", is_champion: false });
    render(<ArenaLeaderboard rows={[champion, notChampion]} extended={null} />);

    expect(screen.getByTestId("arena-champion-c")).toHaveTextContent("Champion — since 2026-01-15");
    expect(screen.getByTestId("arena-champion-d")).toHaveTextContent("");
  });

  it('shows "holds cash" wording when the champion\'s own holds_cash is true, never the generic marker', () => {
    const cashChampion = row({ code: "e", is_champion: true, holds_cash: true, champion_since: "2026-02-01" });
    render(<ArenaLeaderboard rows={[cashChampion]} extended={null} />);

    const marker = screen.getByTestId("arena-champion-e");
    expect(marker).toHaveTextContent("holds cash");
    expect(marker).not.toHaveTextContent("since 2026-02-01");
  });

  it("a non-champion's own holds_cash never produces a champion marker", () => {
    const cashButNotChampion = row({ code: "f", is_champion: false, holds_cash: true });
    render(<ArenaLeaderboard rows={[cashButNotChampion]} extended={null} />);

    expect(screen.getByTestId("arena-champion-f")).toHaveTextContent("");
  });

  it("names a slot with no champion row, in words, rather than leaving it blank", () => {
    const swingNoChampion = row({ code: "g", horizon: "swing", is_champion: false });
    const positionalWithChampion = row({ code: "h", horizon: "positional", is_champion: true, champion_since: "2026-01-01" });
    render(<ArenaLeaderboard rows={[swingNoChampion, positionalWithChampion]} extended={null} />);

    expect(screen.getByTestId("arena-no-champion-swing")).toHaveTextContent("No champion yet for Swing.");
    expect(screen.queryByTestId("arena-no-champion-positional")).not.toBeInTheDocument();
  });

  it('shows "Return since launch" with a dash for CAGR when cagr is null (under twelve live months)', () => {
    const young = row({ code: "i", cagr: null, return_since_launch: "0.0345000000" });
    render(<ArenaLeaderboard rows={[young]} extended={null} />);

    const cell = screen.getByTestId("arena-cagr-i");
    expect(cell).toHaveTextContent("—");
    // Finding 1's fix: a fraction read as a percentage ("0.0345" -> "3.45%"),
    // not the raw fraction string.
    expect(cell).toHaveTextContent("Return since launch: +3.45%");
  });

  it("renders CAGR/max drawdown/cost drag as percentages, not raw fractions (Finding 1)", () => {
    const entrant = row({ code: "pct", cagr: "0.1121763794", max_drawdown: "0.1500000000", cost_drag: "0.0048449564" });
    render(<ArenaLeaderboard rows={[entrant]} extended={null} />);

    const rowEl = screen.getByTestId("arena-row-pct");
    expect(within(rowEl).getByTestId("arena-cagr-pct")).toHaveTextContent("+11.22%");
    expect(rowEl).toHaveTextContent("+15.00%"); // max drawdown
    expect(rowEl).toHaveTextContent("+0.48%"); // cost drag
  });

  it("uses U+2212 for a negative percentage, never an ASCII hyphen", () => {
    const losing = row({ code: "j", cagr: "-0.0512000000" });
    render(<ArenaLeaderboard rows={[losing]} extended={null} />);

    const cell = screen.getByTestId("arena-cagr-j");
    expect(cell.textContent).toContain("−5.12%");
    expect(cell.textContent).not.toContain("-5.12%");
  });

  it("renders the recovery cell from recovery_days/recovered, including the mutation the review caught", () => {
    // The review (Finding 3) inverted `row.recovered ? "${d}d" :
    // "${d}d (ongoing)"` and found no test anywhere reached this column.
    // These three pin the three shapes `recoveryText` can produce.
    const recovered = row({ code: "rec-done", recovery_days: 10, recovered: true });
    const ongoing = row({ code: "rec-ongoing", recovery_days: 10, recovered: false });
    const noDrawdown = row({ code: "rec-none", recovery_days: null, recovered: true });
    render(<ArenaLeaderboard rows={[recovered, ongoing, noDrawdown]} extended={null} />);

    expect(screen.getByTestId("arena-row-rec-done")).toHaveTextContent("10d");
    expect(screen.getByTestId("arena-row-rec-done")).not.toHaveTextContent("ongoing");
    expect(screen.getByTestId("arena-row-rec-ongoing")).toHaveTextContent("10d (ongoing)");
    expect(screen.getByTestId("arena-row-rec-none")).toHaveTextContent("—");
  });

  it("marks the benchmark row distinctly and never gives it a champion marker", () => {
    const benchmark = row({ code: "nifty50_bh", name: "Nifty 50", is_benchmark: true, rank: null, is_champion: false });
    render(<ArenaLeaderboard rows={[benchmark]} extended={null} />);

    const benchmarkRow = screen.getByTestId("arena-row-nifty50_bh");
    expect(within(benchmarkRow).getByText("Benchmark")).toBeInTheDocument();
    expect(screen.getByTestId("arena-champion-nifty50_bh")).toHaveTextContent("");
  });

  it("says so plainly when there are no entrants at all", () => {
    render(<ArenaLeaderboard rows={[]} extended={null} />);
    expect(screen.getByText(/no entrants/i)).toBeInTheDocument();
  });

  it('shows the extended-window disclosure labelled "not used for ranking" when extended is given', () => {
    const extended: ArenaExtended = {
      window: { kind: "extended", start: "2018-01-01", end: "2021-12-31" },
      rows: [row({ code: "k", name: "Extended Entrant", cagr: "0.0700000000" })],
    };
    render(<ArenaLeaderboard rows={[row({ code: "a" })]} extended={extended} />);

    expect(screen.getByText(/not used for ranking/i)).toBeInTheDocument();
    expect(screen.getByTestId("arena-extended-row-k")).toHaveTextContent("Extended Entrant");
  });

  it("renders no extended disclosure at all when extended is null (live mode)", () => {
    render(<ArenaLeaderboard rows={[row({ code: "a" })]} extended={null} />);
    expect(screen.queryByText(/not used for ranking/i)).not.toBeInTheDocument();
  });
});

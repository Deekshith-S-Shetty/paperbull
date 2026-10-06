import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { WatchToggle } from "./WatchToggle";

// The disabled "watchlist still pending" button and the real "not watched"
// button are both named "Watch", so a plain findByRole("button", { name:
// "Watch" }) can resolve to the transient disabled one if the watchlist GET
// hasn't settled yet -- clicking that one is a no-op, since it has no
// onClick at all. Only the real button ever carries aria-pressed, so wait
// for that before treating the button as ready to interact with.
async function findReadyButton(name: "Watch" | "Unwatch") {
  await waitFor(() => expect(screen.getByRole("button", { name })).toHaveAttribute("aria-pressed"));
  return screen.getByRole("button", { name });
}

describe("WatchToggle", () => {
  it("offers to watch a stock that isn't on the list, and posts the id on click", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [] }),
      "POST /api/v1/watchlist": () => ({
        status: 201,
        body: { instrument_id: 7, symbol: "RELIANCE", name: "Reliance Industries Ltd" },
      }),
    });
    renderWithProviders(<WatchToggle instrumentId={7} symbol="RELIANCE" />);
    const button = await findReadyButton("Watch");
    expect(button).toHaveAttribute("aria-pressed", "false");

    await userEvent.click(button);

    await waitFor(() => {
      const postCall = fetchFn.mock.calls.find(([url, init]) => url === "/api/v1/watchlist" && init?.method === "POST");
      expect(postCall).toBeDefined();
      expect(JSON.parse(String(postCall?.[1]?.body))).toEqual({ instrument_id: 7 });
    });

    // A successful watch invalidates the shared ["watchlist"] query, so it
    // is refetched -- deleting the onSuccess invalidation would leave this
    // at exactly one GET forever.
    await waitFor(() => {
      const gets = fetchFn.mock.calls.filter(([url, init]) => url === "/api/v1/watchlist" && (init?.method ?? "GET") === "GET");
      expect(gets.length).toBeGreaterThan(1);
    });
  });

  it("offers to unwatch a stock already on the list, and deletes on click", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/watchlist": () => ({
        status: 200,
        body: [{ instrument_id: 7, symbol: "RELIANCE", name: "Reliance Industries Ltd" }],
      }),
      "DELETE /api/v1/watchlist/7": () => ({ status: 204 }),
    });
    renderWithProviders(<WatchToggle instrumentId={7} symbol="RELIANCE" />);
    const button = await screen.findByRole("button", { name: "Unwatch" });
    expect(button).toHaveAttribute("aria-pressed", "true");

    await userEvent.click(button);

    await waitFor(() => {
      const deleteCall = fetchFn.mock.calls.find(([url, init]) => url === "/api/v1/watchlist/7" && init?.method === "DELETE");
      expect(deleteCall).toBeDefined();
    });
  });

  it("disables the button while the watchlist is still loading, rather than guessing a label", async () => {
    // A request that never resolves -- mockFetch's handlers are synchronous,
    // so this stubs fetch directly, as OrderTicket.test.tsx's "slow preview"
    // case does.
    vi.stubGlobal("fetch", vi.fn((): Promise<Response> => new Promise(() => {})));
    renderWithProviders(<WatchToggle instrumentId={7} symbol="RELIANCE" />);
    expect(await screen.findByRole("button", { name: "Watch" })).toBeDisabled();
    // Pending is not failed: nothing has gone wrong yet, so this branch says
    // nothing. It is the only thing distinguishing the two states, since the
    // label and the disabled state are identical -- the user's options are the
    // same either way.
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("survives a failed watchlist load instead of taking the stock page down with it", async () => {
    // The guard that covers this is the `|| watchlist.isError` half: without
    // it, `watchlist.data` is undefined on a failed load and `.some(...)`
    // throws during render. There is no error boundary anywhere in this app,
    // so that throw does not degrade the toggle -- it blanks the whole
    // StockPage, taking the chart, the quote and the order ticket with it.
    // A watchlist outage must cost the user one button, not the ability to
    // trade.
    mockFetch({
      "GET /api/v1/watchlist": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Watchlist unavailable" } },
      }),
    });
    renderWithProviders(<WatchToggle instrumentId={7} symbol="RELIANCE" />);
    // Waits on the visible message the error branch alone renders -- the
    // pending branch has no alert. Asserting only "disabled and no
    // aria-pressed" would be satisfied by the pending state, which appears
    // first, so the assertions would pass before the failure ever landed and
    // the test would survive the isError guard being removed. Verified: without
    // that guard this fails with the TypeError from `undefined.some`.
    expect(await screen.findByRole("alert")).toHaveTextContent(/watchlist unavailable/i);
    const button = screen.getByRole("button", { name: "Watch" });
    expect(button).toBeDisabled();
    // Still refusing to claim it knows whether this stock is watched.
    expect(button).not.toHaveAttribute("aria-pressed");
  });

  it("surfaces a failed watch and leaves the label unchanged", async () => {
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [] }),
      "POST /api/v1/watchlist": () => ({
        status: 409,
        body: { error: { code: "already_watching", message: "Already on your watchlist" } },
      }),
    });
    renderWithProviders(<WatchToggle instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(await findReadyButton("Watch"));

    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/already on your watchlist/i));
    // No optimistic flip: a failed watch must not read as "Unwatch".
    expect(screen.getByRole("button", { name: "Watch" })).toBeInTheDocument();
  });
});

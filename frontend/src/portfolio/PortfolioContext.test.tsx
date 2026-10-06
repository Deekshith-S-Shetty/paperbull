import { QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { PortfolioProvider, usePortfolio } from "./PortfolioContext";

function Probe() {
  // `isPending`, not `isLoading`: the context no longer publishes the latter,
  // because nothing in production read it and it is the exact flag four
  // separate fixes on this branch warn against handing a caller.
  const { selected, portfolios, isPending, isError } = usePortfolio();
  if (isPending) return <p>loading</p>;
  return (
    <div>
      <span data-testid="selected">{selected?.name ?? "none"}</span>
      <span data-testid="count">{portfolios.length}</span>
      <span data-testid="failed">{isError ? "failed" : "ok"}</span>
    </div>
  );
}

// Lets a test drive the list changing under the provider the way another tab's
// reset does, by re-running the query against a mock that now answers
// differently.
function Refetcher() {
  const queryClient = useQueryClient();
  return (
    <button onClick={() => void queryClient.invalidateQueries({ queryKey: ["portfolios"] })}>
      Refetch
    </button>
  );
}

function Chooser({ id }: { id: number }) {
  const { select } = usePortfolio();
  return <button onClick={() => select(id)}>Choose {id}</button>;
}

function renderProbe(ui: ReactElement = <Probe />) {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PortfolioProvider>{ui}</PortfolioProvider>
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
const fresh = { ...active, id: 11, name: "Fresh" };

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

  it("selects the only portfolio even when it is archived, since it holds all the history", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [archived] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Old"));
  });

  it("moves forward to the new portfolio when the selected one is archived under it", async () => {
    localStorage.setItem("pb_portfolio", "7");
    // `reset_portfolio` keeps the row and flips its status, then funds a new
    // one, so this is exactly the list a reset in another tab produces.
    let body: unknown[] = [active];
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body }) });
    renderProbe(
      <>
        <Probe />
        <Refetcher />
      </>,
    );
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));

    body = [fresh, { ...active, status: "archived" }];
    await userEvent.setup().click(screen.getByRole("button", { name: "Refetch" }));
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Fresh"));
  });

  it("remembers the portfolio it moved forward to, so a reload does not land back on the archived one", async () => {
    localStorage.setItem("pb_portfolio", "7");
    let body: unknown[] = [active];
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body }) });
    renderProbe(
      <>
        <Probe />
        <Refetcher />
      </>,
    );
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));

    body = [fresh, { ...active, status: "archived" }];
    await userEvent.setup().click(screen.getByRole("button", { name: "Refetch" }));
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Fresh"));
    // Moving forward in memory alone leaves the archived id in storage, so the
    // next page load selects it again and `place_order` refuses it -- the
    // original bug, back on the most ordinary action there is.
    expect(localStorage.getItem("pb_portfolio")).toBe("11");
  });

  it("stays moved forward when the list changes again after an archive under it", async () => {
    localStorage.setItem("pb_portfolio", "7");
    let body: unknown[] = [active];
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body }) });
    renderProbe(
      <>
        <Probe />
        <Refetcher />
      </>,
    );
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
    const user = userEvent.setup();

    body = [fresh, { ...active, status: "archived" }];
    await user.click(screen.getByRole("button", { name: "Refetch" }));
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Fresh"));

    // A third list — a reset in yet another tab — must not let the archived
    // choice come back: the decision to move on is made once and stands.
    body = [{ ...fresh, status: "archived" }, { ...active, status: "archived" }, { ...active, id: 13, name: "Newest" }];
    await user.click(screen.getByRole("button", { name: "Refetch" }));
    await waitFor(() => expect(screen.getByTestId("count")).toHaveTextContent("3"));
    expect(screen.getByTestId("selected")).not.toHaveTextContent("Practice");
  });

  it("lets the user choose back into the portfolio it moved away from, to read its history", async () => {
    localStorage.setItem("pb_portfolio", "7");
    let body: unknown[] = [active];
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body }) });
    renderProbe(
      <>
        <Probe />
        <Chooser id={7} />
        <Refetcher />
      </>,
    );
    const user = userEvent.setup();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));

    body = [fresh, { ...active, status: "archived" }];
    await user.click(screen.getByRole("button", { name: "Refetch" }));
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Fresh"));

    // Moving on must not make the archived portfolio unreachable: picking it
    // again is a deliberate choice even though it is the id already stored.
    await user.click(screen.getByRole("button", { name: "Choose 7" }));
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
  });

  it("keeps an archived portfolio that was chosen deliberately, because reading its history is legitimate", async () => {
    let body: unknown[] = [active, archived];
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body }) });
    renderProbe(
      <>
        <Probe />
        <Chooser id={3} />
        <Refetcher />
      </>,
    );
    const user = userEvent.setup();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
    await user.click(screen.getByRole("button", { name: "Choose 3" }));
    expect(screen.getByTestId("selected")).toHaveTextContent("Old");

    // Refetching the same list must not read the deliberate pick as an
    // archive-under-us and bounce the user back to the active portfolio.
    body = [active, archived];
    await user.click(screen.getByRole("button", { name: "Refetch" }));
    await waitFor(() => expect(screen.getByTestId("count")).toHaveTextContent("2"));
    expect(screen.getByTestId("selected")).toHaveTextContent("Old");
  });

  it("honours a remembered archived id with no earlier list, where the history is unknowable", async () => {
    localStorage.setItem("pb_portfolio", "3");
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active, archived] }) });
    renderProbe(
      <>
        <Probe />
        <Refetcher />
      </>,
    );
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Old"));
    await userEvent.setup().click(screen.getByRole("button", { name: "Refetch" }));
    await waitFor(() => expect(screen.getByTestId("count")).toHaveTextContent("2"));
    expect(screen.getByTestId("selected")).toHaveTextContent("Old");
  });

  it("reports a failed list as a failure rather than as an empty list", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({
        status: 500,
        body: { error: { code: "internal", message: "boom" } },
      }),
    });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("failed")).toHaveTextContent("failed"));
    expect(screen.getByTestId("selected")).toHaveTextContent("none");
  });

  it("survives localStorage throwing on both read and write, as in a private window", async () => {
    const getItem = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("denied");
    });
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("denied");
    });
    // An unguarded write throws out of the click handler rather than into the
    // test, so collect what escapes and assert nothing did.
    const escaped: unknown[] = [];
    const onError = (event: ErrorEvent) => {
      escaped.push(event.error);
      event.preventDefault();
    };
    window.addEventListener("error", onError);
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active, archived] }) });
    // `setup.ts` unstubs globals but does not restore mocks, so a failed
    // assertion here would otherwise leak the throwing storage and the error
    // listener into every later test.
    try {
      renderProbe(
        <>
          <Probe />
          <Chooser id={3} />
        </>,
      );
      await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
      // Choosing writes through `remember`, so hostile storage must not break
      // the selection it cannot persist.
      await userEvent.setup().click(screen.getByRole("button", { name: "Choose 3" }));
      expect(screen.getByTestId("selected")).toHaveTextContent("Old");
      // The write has to be attempted, not merely survived: without this the
      // in-memory selection flipping is enough to keep the whole suite green
      // even if persistence is deleted outright.
      expect(setItem).toHaveBeenCalledWith("pb_portfolio", "3");
      expect(escaped).toEqual([]);
    } finally {
      window.removeEventListener("error", onError);
      getItem.mockRestore();
      setItem.mockRestore();
    }
  });

  it("refuses to run outside a provider, so a missing one fails loudly", () => {
    // React logs the thrown render error; silence it so the expected failure
    // does not read as a broken test run.
    const logged = vi.spyOn(console, "error").mockImplementation(() => {});
    expect(() => render(<Probe />)).toThrow(/inside a PortfolioProvider/);
    logged.mockRestore();
  });
});

import { onlineManager } from "@tanstack/react-query";
import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { PortfolioSwitcher } from "./PortfolioSwitcher";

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
const second = { ...active, id: 9, name: "Second" };

describe("PortfolioSwitcher", () => {
  it("offers nothing while the list is still loading", () => {
    // A list not yet fetched is not an empty one. Without this, a user with
    // several portfolios sees "Create a portfolio" flash before the request
    // settles -- the same empty-versus-unknown conflation as the error case.
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [active, second] }),
    });
    const { container } = renderWithPortfolio(<PortfolioSwitcher />);
    expect(container).toBeEmptyDOMElement();
    expect(screen.queryByRole("button", { name: /create a portfolio/i })).toBeNull();
  });

  it("offers nothing when a first load is paused offline, where nothing is in flight and no list has arrived", () => {
    // Offline, a first load reports isLoading false and isFetching false while
    // data is still undefined, so a guard on isLoading lets it through. Clicking
    // the create button it then shows queues a paused mutation that fires on
    // reconnect, making exactly the duplicate the error guard exists to prevent.
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [active, second] }),
    });
    onlineManager.setOnline(false);
    try {
      const { container } = renderWithPortfolio(<PortfolioSwitcher />);
      expect(container).toBeEmptyDOMElement();
      expect(screen.queryByRole("button", { name: /create a portfolio/i })).toBeNull();
    } finally {
      // Unmount before going back online, so the resumed fetch cannot land on a
      // mounted tree, and restore the flag either way so later tests are not
      // left offline.
      cleanup();
      onlineManager.setOnline(true);
    }
  });

  it("hides the picker but keeps the New button when exactly one active portfolio exists", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active] }) });
    renderWithPortfolio(<PortfolioSwitcher />);
    // A picker with one option is noise, but this is the app's only way to
    // create a portfolio, so hiding it too would make one portfolio a dead end.
    expect(await screen.findByRole("button", { name: "New" })).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  it("shows the picker when the only portfolio is archived, so the user can see it cannot trade", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [archived] }) });
    renderWithPortfolio(<PortfolioSwitcher />);
    const select = await screen.findByRole("combobox", { name: "Portfolio" });
    expect(screen.getByRole("option", { name: "Old (archived)" })).toBeInTheDocument();
    expect(select).toHaveValue("3");
  });

  it("renders nothing when the portfolio list failed, rather than offering to create a duplicate", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({
        status: 500,
        body: { error: { code: "internal", message: "boom" } },
      }),
    });
    const { container } = renderWithPortfolio(<PortfolioSwitcher />);
    // The backend caps neither the number of portfolios nor their names, so a
    // create button shown on a failed list makes a real duplicate.
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(screen.queryByRole("button", { name: "Create a portfolio" })).not.toBeInTheDocument();
  });

  it("surfaces a failed creation instead of silently doing nothing", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [active, second] }),
      "POST /api/v1/portfolios": () => ({
        status: 503,
        body: { error: { code: "unavailable", message: "Could not create a portfolio" } },
      }),
    });
    renderWithPortfolio(<PortfolioSwitcher />);
    await userEvent.setup().click(await screen.findByRole("button", { name: "New" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not create a portfolio");
  });

  it("offers to create a portfolio when the user has none yet", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [] }),
      "POST /api/v1/portfolios": () => ({ status: 200, body: active }),
    });
    renderWithPortfolio(<PortfolioSwitcher />);
    const button = await screen.findByRole("button", { name: "Create a portfolio" });
    await userEvent.setup().click(button);
    const postCall = fetchFn.mock.calls.find(([url, init]) => url === "/api/v1/portfolios" && init?.method === "POST");
    expect(postCall).toBeDefined();
  });

  it("lists every portfolio, labelling archived ones, when more than one exists", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active, archived] }) });
    renderWithPortfolio(<PortfolioSwitcher />);
    const select = await screen.findByRole("combobox", { name: "Portfolio" });
    expect(screen.getByRole("option", { name: "Practice" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Old (archived)" })).toBeInTheDocument();
    expect(select).toHaveValue("7");
  });

  it("switches the selection when a different portfolio is chosen", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active, second] }) });
    renderWithPortfolio(<PortfolioSwitcher />);
    const select = await screen.findByRole("combobox", { name: "Portfolio" });
    await userEvent.setup().selectOptions(select, "Second");
    expect(select).toHaveValue("9");
  });

  it("shows a New button alongside the select to add another portfolio", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active, second] }) });
    renderWithPortfolio(<PortfolioSwitcher />);
    await screen.findByRole("combobox", { name: "Portfolio" });
    expect(screen.getByRole("button", { name: "New" })).toBeInTheDocument();
  });
});

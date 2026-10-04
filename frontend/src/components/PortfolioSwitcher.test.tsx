import { screen, waitFor } from "@testing-library/react";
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
  it("renders nothing when exactly one active portfolio exists", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active] }) });
    const { container } = renderWithPortfolio(<PortfolioSwitcher />);
    // A picker with one option is noise; wait for the query to settle, then
    // confirm the component renders nothing rather than an empty <select>.
    await waitFor(() => expect(container).toBeEmptyDOMElement());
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

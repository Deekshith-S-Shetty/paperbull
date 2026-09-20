import { fireEvent, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router";
import { describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { StockSearch } from "./StockSearch";

const instruments = [
  { id: 7, isin: "INE002A01018", symbol: "RELIANCE", name: "Reliance Industries Limited", series: "EQ", is_sme: false, is_t2t: false, in_equity_master: true, last_traded_on: "2026-09-11" },
  { id: 9, isin: "INE1GYP01013", symbol: "AAKAAR", name: "AAKAAR MEDICAL TECHNO LTD", series: "SM", is_sme: true, is_t2t: false, in_equity_master: false, last_traded_on: "2026-09-11" },
];

function renderSearch() {
  return renderWithProviders(
    <Routes>
      <Route path="/" element={<StockSearch debounceMs={0} />} />
      <Route path="/stocks/:instrumentId" element={<p>stock page</p>} />
    </Routes>,
  );
}

describe("StockSearch", () => {
  it("lists matches and navigates on click", async () => {
    mockFetch({ "GET /api/v1/instruments?search=re&limit=10": () => ({ status: 200, body: instruments }) });
    renderSearch();
    fireEvent.change(screen.getByRole("combobox", { name: "Search stocks" }), { target: { value: "re" } });
    const option = await screen.findByRole("option", { name: /^RELIANCE Reliance Industries Limited$/ });
    await userEvent.setup().click(option);
    expect(await screen.findByText("stock page")).toBeInTheDocument();
  });

  it("supports keyboard selection", async () => {
    mockFetch({ "GET /api/v1/instruments?search=a&limit=10": () => ({ status: 200, body: instruments }) });
    renderSearch();
    const input = screen.getByRole("combobox", { name: "Search stocks" });
    fireEvent.change(input, { target: { value: "a" } });
    await screen.findByRole("option", { name: /AAKAAR/ });
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(screen.getByRole("option", { name: /AAKAAR/ })).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(await screen.findByText("stock page")).toBeInTheDocument();
  });

  it("shows an empty state and ignores whitespace", async () => {
    const fetchFn = mockFetch({ "GET /api/v1/instruments?search=zzz&limit=10": () => ({ status: 200, body: [] }) });
    renderSearch();
    const input = screen.getByRole("combobox", { name: "Search stocks" });
    fireEvent.change(input, { target: { value: "   " } });
    expect(fetchFn).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "zzz" } });
    expect(await screen.findByText("No matches")).toBeInTheDocument();
  });

  it("marks the combobox as a list autocomplete", () => {
    mockFetch({});
    renderSearch();
    expect(screen.getByRole("combobox", { name: "Search stocks" })).toHaveAttribute(
      "aria-autocomplete",
      "list",
    );
  });
});

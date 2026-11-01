import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "../test/renderApp";
import { OrdersTable } from "./OrdersTable";

const pending = {
  id: 11,
  instrument_id: 7,
  symbol: "RELIANCE",
  side: "buy",
  type: "limit",
  qty: "10.00000000",
  limit_price: "1200.0000",
  validity: "DAY",
  status: "pending",
  reserved_amount: "12074.25",
  rejection_reason: null,
  cancel_reason: null,
  placed_at: "2026-09-28T05:00:00Z",
  expires_at: "2026-09-28T10:00:00Z",
};

describe("OrdersTable", () => {
  it("shows an order's side, quantity and limit", () => {
    renderWithProviders(<OrdersTable orders={[pending]} />);
    const row = screen.getByRole("row", { name: /RELIANCE/ });
    expect(row).toHaveTextContent(/buy/i);
    expect(row).toHaveTextContent("10");
    expect(row).toHaveTextContent("₹1,200.00");
  });

  it("shows the cash a pending buy has reserved", () => {
    renderWithProviders(<OrdersTable orders={[pending]} />);
    expect(screen.getByText("₹12,074.25")).toBeInTheDocument();
  });

  it("offers cancel only on a pending order", async () => {
    const onCancel = vi.fn();
    renderWithProviders(
      <OrdersTable
        orders={[pending, { ...pending, id: 12, status: "filled" }]}
        onCancel={onCancel}
      />,
    );
    const buttons = screen.getAllByRole("button", { name: "Cancel" });
    expect(buttons).toHaveLength(1);
    await userEvent.click(buttons[0]);
    expect(onCancel).toHaveBeenCalledWith(11);
  });

  it.each(["filled", "cancelled", "rejected", "expired"] as const)(
    "offers no cancel control on a %s order",
    (status) => {
      renderWithProviders(
        <OrdersTable orders={[{ ...pending, status }]} onCancel={vi.fn()} />,
      );
      expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
    },
  );

  it("explains a rejection rather than just saying rejected", () => {
    renderWithProviders(
      <OrdersTable
        orders={[{ ...pending, status: "rejected", rejection_reason: "Not enough cash" }]}
      />,
    );
    expect(screen.getByText(/not enough cash/i)).toBeInTheDocument();
  });

  it("shows a market order's missing limit as a dash", () => {
    renderWithProviders(
      <OrdersTable orders={[{ ...pending, type: "market", limit_price: null }]} />,
    );
    expect(screen.getByRole("row", { name: /RELIANCE/ })).toHaveTextContent("—");
  });

  it("says so plainly when there are no orders", () => {
    renderWithProviders(<OrdersTable orders={[]} />);
    expect(screen.getByText(/no orders/i)).toBeInTheDocument();
  });

  it("explains a cancellation the trader did not make, on that order's own row", () => {
    // Task 8 added Order.cancel_reason specifically so the engine's own
    // cancellations (today, only the corporate-actions applier) stop being
    // indistinguishable from a trader's own POST /orders/{id}/cancel.
    renderWithProviders(
      <OrdersTable
        orders={[{ ...pending, status: "cancelled", cancel_reason: "corporate_action" }]}
      />,
    );
    expect(
      screen.getByText("This order was cancelled because of a corporate action."),
    ).toBeInTheDocument();
  });

  it("explains nothing extra for a cancellation the trader made themselves", () => {
    // cancel_reason is null for a trader's own cancel and for
    // reset_portfolio's bulk cancel -- the explanation must not appear then.
    renderWithProviders(
      <OrdersTable orders={[{ ...pending, status: "cancelled", cancel_reason: null }]} />,
    );
    expect(screen.queryByText(/corporate action/i)).not.toBeInTheDocument();
  });
});

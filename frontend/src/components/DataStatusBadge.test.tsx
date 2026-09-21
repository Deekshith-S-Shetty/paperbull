import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DataStatusBadge } from "./DataStatusBadge";

const base = { source: "", mode: null, since: null, detail: "", market_open: null, delayed: true, upstox_token_expires_on: null, upstox_token_days_left: null };

describe("DataStatusBadge", () => {
  it("labels a live feed", () => {
    render(<DataStatusBadge feed={{ ...base, state: "live", source: "upstox_ws", mode: "live", delayed: false }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Live");
  });

  it("names the source when delayed", () => {
    render(<DataStatusBadge feed={{ ...base, state: "delayed", source: "yfinance", mode: "delayed" }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Delayed · yfinance");
  });

  it("distinguishes a closed market from a dead feed", () => {
    const { rerender } = render(<DataStatusBadge feed={{ ...base, state: "off", market_open: false }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Market closed");
    rerender(<DataStatusBadge feed={{ ...base, state: "off" }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Not streaming");
    rerender(<DataStatusBadge feed={{ ...base, state: "stale", detail: "reconnecting" }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Stale");
  });

  it("renders nothing without a feed", () => {
    const { container } = render(<DataStatusBadge feed={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});

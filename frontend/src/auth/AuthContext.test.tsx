import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { apiFetch } from "../api/client";
import { mockFetch } from "../test/fetchMock";
import { AuthProvider, useAuth } from "./AuthContext";

const me = () => ({ status: 200, body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf" } });

function Probe() {
  const { state, logout } = useAuth();
  return (
    <div>
      <p data-testid="status">{state.status}</p>
      <button onClick={() => void apiFetch("/system/status").catch(() => undefined)}>Load</button>
      <button onClick={() => void logout().catch(() => undefined)}>Out</button>
    </div>
  );
}

describe("AuthProvider", () => {
  it("drops to anonymous when any API call returns 401", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/system/status": () => ({
        status: 401,
        body: { error: { code: "not_authenticated", message: "Please log in", request_id: "r" } },
      }),
    });
    render(<AuthProvider><Probe /></AuthProvider>);
    expect(await screen.findByText("authenticated")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Load" }));
    expect(await screen.findByText("anonymous")).toBeInTheDocument();
  });

  it("ends anonymous even when the logout request fails", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "POST /api/v1/auth/logout": () => ({ status: 500, body: { error: { code: "internal_error", message: "x", request_id: "r" } } }),
    });
    render(<AuthProvider><Probe /></AuthProvider>);
    expect(await screen.findByText("authenticated")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Out" }));
    expect(await screen.findByText("anonymous")).toBeInTheDocument();
  });
});

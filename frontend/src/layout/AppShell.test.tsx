import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import App from "../App";
import { AuthProvider } from "../auth/AuthContext";
import { mockFetch } from "../test/fetchMock";

const me = () => ({
  status: 200,
  body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf-123" },
});

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <App />
      </AuthProvider>
    </MemoryRouter>,
  );
}

describe("app shell", () => {
  it("shows sidebar navigation and the signed-in email", async () => {
    mockFetch({ "GET /api/v1/auth/me": me });
    renderAt("/");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    for (const label of [
      "Dashboard",
      "Recommendations",
      "Portfolio",
      "Orders",
      "Watchlist",
      "Track record",
      "System status",
    ]) {
      expect(within(nav).getByRole("link", { name: label })).toBeInTheDocument();
    }
    expect(screen.getByText("a@example.com")).toBeInTheDocument();
  });

  it("navigates to a later-milestone page", async () => {
    mockFetch({ "GET /api/v1/auth/me": me });
    renderAt("/");
    await userEvent.setup().click(await screen.findByRole("link", { name: "Track record" }));
    expect(await screen.findByRole("heading", { name: "Track record" })).toBeInTheDocument();
    expect(screen.getByText(/milestone M3/)).toBeInTheDocument();
  });

  it("logs out with the CSRF token and returns to login", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/auth/me": me,
      "POST /api/v1/auth/logout": () => ({ status: 204 }),
    });
    renderAt("/");
    await userEvent.setup().click(await screen.findByRole("button", { name: "Log out" }));
    expect(await screen.findByRole("heading", { name: "Log in to PaperBull" })).toBeInTheDocument();
    const logoutCall = fetchFn.mock.calls.find(([url]) => url === "/api/v1/auth/logout");
    expect((logoutCall?.[1]?.headers as Record<string, string>)["X-CSRF-Token"]).toBe("csrf-123");
  });
});

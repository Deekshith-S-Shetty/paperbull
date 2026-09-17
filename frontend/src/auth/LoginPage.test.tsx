import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderApp } from "../test/renderApp";

const unauthenticated = () => ({
  status: 401,
  body: { error: { code: "not_authenticated", message: "Please log in", request_id: "r" } },
});

describe("login", () => {
  it("redirects anonymous users to login", async () => {
    mockFetch({ "GET /api/v1/auth/me": unauthenticated });
    renderApp("/portfolio");
    expect(await screen.findByRole("heading", { name: "Log in to PaperBull" })).toBeInTheDocument();
  });

  it("logs in and lands on the dashboard", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/auth/me": unauthenticated,
      "POST /api/v1/auth/login": () => ({
        status: 200,
        body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf" },
      }),
    });
    renderApp("/login");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Email"), "a@example.com");
    await user.type(screen.getByLabelText("Password"), "long enough pw");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    expect(await screen.findByRole("heading", { name: "Dashboard" })).toBeInTheDocument();
    const loginCall = fetchFn.mock.calls.find(([url]) => url === "/api/v1/auth/login");
    expect(JSON.parse(String(loginCall?.[1]?.body))).toEqual({
      email: "a@example.com",
      password: "long enough pw",
    });
  });

  it("shows the server error message", async () => {
    mockFetch({
      "GET /api/v1/auth/me": unauthenticated,
      "POST /api/v1/auth/login": () => ({
        status: 401,
        body: { error: { code: "invalid_credentials", message: "Incorrect email or password", request_id: "r" } },
      }),
    });
    renderApp("/login");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Email"), "a@example.com");
    await user.type(screen.getByLabelText("Password"), "wrong password");
    await user.click(screen.getByRole("button", { name: "Log in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Incorrect email or password");
  });
});

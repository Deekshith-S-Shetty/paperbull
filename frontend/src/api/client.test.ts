import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { ApiError, apiFetch, setCsrfToken, setUnauthorizedHandler } from "./client";

afterEach(() => setCsrfToken(null));

describe("apiFetch", () => {
  it("prefixes the API path and parses JSON", async () => {
    mockFetch({ "GET /api/v1/health": () => ({ status: 200, body: { status: "ok" } }) });
    await expect(apiFetch<{ status: string }>("/health")).resolves.toEqual({ status: "ok" });
  });

  it("adds the CSRF header on writes but not reads", async () => {
    setCsrfToken("tok");
    const fn = mockFetch({
      "GET /api/v1/auth/me": () => ({ status: 200, body: {} }),
      "POST /api/v1/auth/logout": () => ({ status: 204 }),
    });
    await apiFetch("/auth/me");
    await apiFetch("/auth/logout", { method: "POST" });
    const getHeaders = fn.mock.calls[0][1]?.headers as Record<string, string>;
    const postHeaders = fn.mock.calls[1][1]?.headers as Record<string, string>;
    expect(getHeaders["X-CSRF-Token"]).toBeUndefined();
    expect(postHeaders["X-CSRF-Token"]).toBe("tok");
  });

  it("returns undefined for 204", async () => {
    mockFetch({ "POST /api/v1/auth/logout": () => ({ status: 204 }) });
    await expect(apiFetch("/auth/logout", { method: "POST" })).resolves.toBeUndefined();
  });

  it("maps the error envelope to ApiError", async () => {
    mockFetch({
      "POST /api/v1/auth/login": () => ({
        status: 401,
        body: { error: { code: "invalid_credentials", message: "Incorrect email or password", request_id: "r1" } },
      }),
    });
    const err = await apiFetch("/auth/login", { method: "POST", body: {} }).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 401, code: "invalid_credentials", requestId: "r1" });
    expect((err as ApiError).message).toBe("Incorrect email or password");
  });

  it("notifies the unauthorized handler for non-auth 401s only", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    const envelope = { error: { code: "not_authenticated", message: "Please log in", request_id: "r" } };
    mockFetch({
      "GET /api/v1/system/status": () => ({ status: 401, body: envelope }),
      "POST /api/v1/auth/login": () => ({ status: 401, body: envelope }),
    });
    await expect(apiFetch("/system/status")).rejects.toBeInstanceOf(ApiError);
    await expect(apiFetch("/auth/login", { method: "POST", body: {} })).rejects.toBeInstanceOf(ApiError);
    expect(handler).toHaveBeenCalledTimes(1);
    setUnauthorizedHandler(null);
  });
});

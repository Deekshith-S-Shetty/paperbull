import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";

// This Node runtime ships a real global WebSocket, so a test that forgets to
// stub one out for a live-price component (via mockWebSocket() in
// src/test/socketMock.ts) doesn't fail loudly with "WebSocket is not
// defined" -- useLiveTicks' `new WebSocket(...)` quietly opens a real
// connection to a server that isn't running. That connection fails only
// asynchronously, well after a synchronous test has already finished, so the
// test passes anyway while leaking a slow, flaky, half-open socket. Installing
// a throwing default here turns that silent gap into an immediate, legible
// failure. A test that calls mockWebSocket() overrides this before it
// renders anything, and afterEach's unstubAllGlobals() below clears the
// override so the next test's beforeEach can re-arm the guard.
class NoWebSocketConfigured {
  constructor() {
    throw new Error(
      "this test renders a live-price component: call mockWebSocket() from src/test/socketMock.ts first",
    );
  }
}

beforeEach(() => {
  vi.stubGlobal("WebSocket", NoWebSocketConfigured as unknown as typeof WebSocket);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

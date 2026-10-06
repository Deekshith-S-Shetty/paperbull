import { vi } from "vitest";

export type Handler = (init?: RequestInit) => { status: number; body?: unknown };

export function mockFetch(routes: Record<string, Handler>) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const key = `${init?.method ?? "GET"} ${url}`;
    const handler = routes[key];
    if (!handler) throw new Error(`Unmocked fetch: ${key}`);
    const { status, body } = handler(init);
    return new Response(status === 204 ? null : JSON.stringify(body ?? {}), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

// `mockFetch`'s handlers resolve synchronously, which cannot reproduce "the
// portfolio has landed but holdings haven't" -- the gap a figure derived from
// `holdings.data ?? []` silently fills with a wrong number. This holds one
// named route up by a real delay while every other route resolves as usual.
//
// Shared rather than copied per test file: the Dashboard and the Portfolio
// screen both need exactly this, and the whole point of the fix wave is that
// the two screens stop having two shapes for one problem.
export function mockDelayedFetch(
  routes: Record<string, Handler>,
  delayedRoute: string,
  delayMs: number,
) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const key = `${init?.method ?? "GET"} ${url}`;
    if (key === delayedRoute) await new Promise((resolve) => setTimeout(resolve, delayMs));
    const handler = routes[key];
    if (!handler) throw new Error(`Unmocked fetch: ${key}`);
    const { status, body } = handler(init);
    return new Response(status === 204 ? null : JSON.stringify(body ?? {}), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

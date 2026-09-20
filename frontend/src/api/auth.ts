import { apiFetch } from "./client";
import type { components } from "./schema";

export type User = components["schemas"]["UserOut"];
export type AuthResponse = components["schemas"]["AuthOut"];

export const authApi = {
  me: () => apiFetch<AuthResponse>("/auth/me"),
  login: (email: string, password: string) =>
    apiFetch<AuthResponse>("/auth/login", { method: "POST", body: { email, password } }),
  signup: (email: string, password: string) =>
    apiFetch<AuthResponse>("/auth/signup", { method: "POST", body: { email, password } }),
  logout: () => apiFetch<void>("/auth/logout", { method: "POST" }),
};

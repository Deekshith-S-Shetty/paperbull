import { apiFetch } from "./client";

export interface User {
  id: string;
  email: string;
}

export interface AuthResponse {
  user: User;
  csrf_token: string;
}

export const authApi = {
  me: () => apiFetch<AuthResponse>("/auth/me"),
  login: (email: string, password: string) =>
    apiFetch<AuthResponse>("/auth/login", { method: "POST", body: { email, password } }),
  signup: (email: string, password: string) =>
    apiFetch<AuthResponse>("/auth/signup", { method: "POST", body: { email, password } }),
  logout: () => apiFetch<void>("/auth/logout", { method: "POST" }),
};

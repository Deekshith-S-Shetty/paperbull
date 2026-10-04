import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { NavLink, Outlet, useNavigate } from "react-router";
import { marketDataApi } from "../api/marketData";
import { useAuth } from "../auth/AuthContext";
import { PortfolioSwitcher } from "../components/PortfolioSwitcher";
import { StockSearch } from "../components/StockSearch";
import { PortfolioProvider } from "../portfolio/PortfolioContext";

function TokenBanner() {
  const feed = useQuery({ queryKey: ["feed"], queryFn: () => marketDataApi.feed(), refetchInterval: 300_000 });
  const [dismissed, setDismissed] = useState(() => {
    try {
      return sessionStorage.getItem("pb_token_banner") === "dismissed";
    } catch {
      return false;
    }
  });
  const daysLeft = feed.data?.upstox_token_days_left ?? null;
  if (dismissed || daysLeft === null || daysLeft > 30) return null;
  return (
    <div role="alert" className="flex items-center justify-between gap-3 border-b border-amber-200 bg-amber-50 px-4 py-2 text-sm text-amber-900">
      <span>
        Upstox data token expires in {daysLeft} days ({feed.data?.upstox_token_expires_on}). Generate a new
        Analytics Token and update PAPERBULL_UPSTOX_ACCESS_TOKEN.
      </span>
      <button
        onClick={() => {
          try {
            sessionStorage.setItem("pb_token_banner", "dismissed");
          } catch {
            /* private mode: dismiss for this render only */
          }
          setDismissed(true);
        }}
        className="rounded border border-amber-300 px-2 py-0.5"
      >
        Dismiss
      </button>
    </div>
  );
}

const LINKS = [
  { to: "/", label: "Dashboard", icon: "🏠" },
  { to: "/recommendations", label: "Recommendations", icon: "✨" },
  { to: "/portfolio", label: "Portfolio", icon: "💼" },
  { to: "/orders", label: "Orders", icon: "🧾" },
  { to: "/watchlist", label: "Watchlist", icon: "⭐" },
  { to: "/track-record", label: "Track record", icon: "📈" },
  { to: "/system", label: "System status", icon: "🩺" },
];

export function AppShell() {
  const { state, logout } = useAuth();
  const navigate = useNavigate();
  const email = state.status === "authenticated" ? state.user.email : "";

  async function handleLogout() {
    await logout().catch(() => undefined);
    // Explicit logout always returns to a clean login page (no "from" redirect
    // target), so the next login lands on the Dashboard rather than wherever
    // the user happened to be browsing before logging out.
    navigate("/login", { replace: true });
  }

  return (
    // The portfolio list needs an authenticated session, so it is fetched
    // here inside the shell rather than around <App /> — the login and
    // signup pages must never issue this request.
    <PortfolioProvider>
      <div className="flex min-h-screen flex-col md:flex-row">
        <aside className="border-b border-slate-200 bg-white md:w-56 md:border-b-0 md:border-r">
          <div className="px-4 py-4 text-lg font-bold">PaperBull</div>
          <nav aria-label="Main" className="flex gap-1 overflow-x-auto px-2 pb-2 md:flex-col md:pb-4">
            {LINKS.map((l) => (
              <NavLink
                key={l.to}
                to={l.to}
                end={l.to === "/"}
                className={({ isActive }) =>
                  `whitespace-nowrap rounded-md px-3 py-2 text-sm ${
                    isActive ? "bg-emerald-50 font-semibold text-emerald-700" : "text-slate-600 hover:bg-slate-100"
                  }`
                }
              >
                <span aria-hidden="true" className="mr-2">{l.icon}</span>
                {l.label}
              </NavLink>
            ))}
          </nav>
        </aside>
        <div className="flex flex-1 flex-col">
          <header className="flex items-center justify-between gap-3 border-b border-slate-200 bg-white px-4 py-3">
            <StockSearch />
            <div className="flex items-center gap-3">
              <PortfolioSwitcher />
              <span className="text-sm text-slate-600">{email}</span>
              <button onClick={() => void handleLogout()} className="rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100">
                Log out
              </button>
            </div>
          </header>
          <TokenBanner />
          <main className="flex-1 p-4 md:p-6">
            <Outlet />
          </main>
        </div>
      </div>
    </PortfolioProvider>
  );
}

import { NavLink, Outlet, useNavigate } from "react-router";
import { useAuth } from "../auth/AuthContext";
import { StockSearch } from "../components/StockSearch";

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
            <span className="text-sm text-slate-600">{email}</span>
            <button onClick={() => void handleLogout()} className="rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100">
              Log out
            </button>
          </div>
        </header>
        <main className="flex-1 p-4 md:p-6">
          <Outlet />
        </main>
      </div>
    </div>
  );
}

import { useAuth } from "../auth/AuthContext";

export function DashboardPage() {
  const { state } = useAuth();
  return (
    <section className="space-y-2">
      <h1 className="text-2xl font-semibold">Dashboard</h1>
      <p className="text-slate-600">
        Welcome{state.status === "authenticated" ? `, ${state.user.email}` : ""}. Your practice portfolio will
        appear here once paper trading is available (milestone M2).
      </p>
    </section>
  );
}

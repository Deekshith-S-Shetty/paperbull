import { useMutation, useQueryClient } from "@tanstack/react-query";
import { tradingApi } from "../api/trading";
import { usePortfolio } from "../portfolio/PortfolioContext";

export function PortfolioSwitcher() {
  const { portfolios, selectedId, select } = usePortfolio();
  const queryClient = useQueryClient();
  const create = useMutation({
    mutationFn: () => tradingApi.createPortfolio("Practice"),
    onSuccess: (fresh) => {
      void queryClient.invalidateQueries({ queryKey: ["portfolios"] });
      select(fresh.id);
    },
  });

  // Nothing to switch between, so the control would be noise.
  if (portfolios.length === 0) {
    return (
      <button
        onClick={() => create.mutate()}
        disabled={create.isPending}
        className="rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100"
      >
        Create a portfolio
      </button>
    );
  }

  // A picker with exactly one (active) option is also noise — show nothing.
  // An archived-only portfolio still shows the picker, since the archived
  // label and the "New" button both matter there.
  if (portfolios.length === 1 && portfolios[0].status === "active") {
    return null;
  }

  return (
    <div className="flex items-center gap-2">
      <label htmlFor="portfolio" className="sr-only">
        Portfolio
      </label>
      <select
        id="portfolio"
        value={selectedId ?? ""}
        onChange={(e) => select(Number(e.target.value))}
        className="rounded-md border border-slate-300 px-2 py-1 text-sm"
      >
        {portfolios.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
            {p.status === "archived" ? " (archived)" : ""}
          </option>
        ))}
      </select>
      <button
        onClick={() => create.mutate()}
        disabled={create.isPending}
        className="rounded-md border border-slate-300 px-2 py-1 text-sm hover:bg-slate-100"
      >
        New
      </button>
    </div>
  );
}

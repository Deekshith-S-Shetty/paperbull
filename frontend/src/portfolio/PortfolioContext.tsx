import { useQuery } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { tradingApi } from "../api/trading";
import type { Portfolio } from "../api/types";

const REMEMBERED = "pb_portfolio";

function remembered(): number | null {
  try {
    const raw = localStorage.getItem(REMEMBERED);
    const id = raw === null ? Number.NaN : Number(raw);
    return Number.isInteger(id) ? id : null;
  } catch {
    return null; // private window, or site data blocked
  }
}

function remember(id: number): void {
  try {
    localStorage.setItem(REMEMBERED, String(id));
  } catch {
    /* the selection simply does not persist; the app still works */
  }
}

type PortfolioState = {
  portfolios: Portfolio[];
  selected: Portfolio | null;
  selectedId: number | null;
  select: (id: number) => void;
  isLoading: boolean;
};

const Context = createContext<PortfolioState | null>(null);

export function PortfolioProvider({ children }: { children: ReactNode }) {
  const [chosen, setChosen] = useState<number | null>(() => remembered());
  const query = useQuery({ queryKey: ["portfolios"], queryFn: () => tradingApi.portfolios() });
  const portfolios = query.data ?? [];

  // Resolve the selection on every render rather than storing it: the list can
  // change under us (a reset archives one and creates another), and a stored id
  // would go stale. Preference order: what the user chose, then any active
  // portfolio, then whatever exists.
  const selected = useMemo(() => {
    const byChoice = portfolios.find((p) => p.id === chosen);
    if (byChoice) return byChoice;
    return portfolios.find((p) => p.status === "active") ?? portfolios[0] ?? null;
  }, [portfolios, chosen]);

  const select = useCallback((id: number) => {
    setChosen(id);
    remember(id);
  }, []);

  const value = useMemo<PortfolioState>(
    () => ({
      portfolios,
      selected,
      selectedId: selected?.id ?? null,
      select,
      isLoading: query.isLoading,
    }),
    [portfolios, selected, select, query.isLoading],
  );

  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function usePortfolio(): PortfolioState {
  const value = useContext(Context);
  if (value === null) throw new Error("usePortfolio must be used inside a PortfolioProvider");
  return value;
}

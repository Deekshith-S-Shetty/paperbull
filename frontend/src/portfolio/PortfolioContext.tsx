import { useQuery } from "@tanstack/react-query";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { tradingApi } from "../api/trading";
import type { Portfolio } from "../api/types";

const REMEMBERED = "pb_portfolio";

// One sentence for "you have no portfolio", said identically by every screen
// that gates on an empty list. It was four different sentences -- "to start
// paper trading", "to start trading", "to start placing orders" -- which read
// as four unrelated states rather than one. Lives here because every screen
// that says it already reads this module for the list itself.
export const NO_PORTFOLIO = "Create a portfolio to start paper trading.";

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
  // True whenever no list has arrived yet, whichever reason the fetch is not
  // running for: paused offline, or a query not enabled yet. React Query's
  // `isLoading` is narrower -- pending *and* fetching -- so a consumer that
  // read it to decide whether a list is known mistook a paused first load for
  // an empty account. It was exposed here alongside this flag with no
  // production consumer at all, which is the one shape four separate fixes on
  // this branch warn against handing a caller; it is not published any more.
  isPending: boolean;
  isError: boolean;
};

const Context = createContext<PortfolioState | null>(null);

// Each deliberate pick gets a fresh object, so re-picking the id the provider
// has already moved on from still registers as a new choice rather than as an
// identical value React would bail out of re-rendering for.
type Choice = { id: number };

export function PortfolioProvider({ children }: { children: ReactNode }) {
  const [chosen, setChosen] = useState<Choice | null>(() => {
    const id = remembered();
    return id === null ? null : { id };
  });
  const query = useQuery({ queryKey: ["portfolios"], queryFn: () => tradingApi.portfolios() });
  const portfolios = query.data ?? [];

  // Whether the chosen portfolio has been seen active since it was chosen.
  // `reset_portfolio` keeps the row and only flips its status to archived, and
  // `list_portfolios` returns both, so a chosen id never vanishes from the
  // list. What matters is therefore the active -> archived transition, and the
  // list on its own cannot show a transition.
  const seen = useRef<{ choice: Choice | null; active: boolean }>({ choice: null, active: false });

  const selected = useMemo(() => {
    // Keyed on the choice object rather than its id: a refetch of an unchanged
    // list keeps the history, while a deliberate pick always starts fresh.
    //
    // This is a render-phase side effect, safe only because nothing in the app
    // uses `startTransition`: a transition React discards after rendering it
    // with a different `chosen` would reset the flag below to false, and the
    // archive-under-us detection would silently stop working. Whoever adopts
    // transitions has to move this history out of a ref written during render.
    if (seen.current.choice !== chosen) seen.current = { choice: chosen, active: false };

    const byChoice = portfolios.find((p) => p.id === chosen?.id);
    // Active when it was chosen and archived now means it was archived under
    // us -- a reset in another tab, or on another device -- so move forward to
    // an active one, because `place_order` refuses an archived portfolio. Two
    // cases deliberately stay put: a portfolio chosen while already archived,
    // since reading a reset portfolio's history is legitimate, and a remembered
    // id after a reload, where `seen` starts empty because the history is
    // genuinely unknowable. The flag only ever turns on, so a later refetch
    // cannot re-read an archive-under-us as a deliberate pick.
    const archivedUnderUs = byChoice?.status === "archived" && seen.current.active;
    if (byChoice?.status === "active") seen.current.active = true;
    if (byChoice && !archivedUnderUs) return byChoice;

    // Else the first active portfolio, else whatever exists -- an
    // archived-only list is still all the history the user has -- else nothing.
    return portfolios.find((p) => p.status === "active") ?? portfolios[0] ?? null;
  }, [portfolios, chosen]);

  // Moving forward in memory alone leaves the archived id in storage, so the
  // next page load selects it again and `place_order` refuses it. Written from
  // an effect rather than from the memo, which already carries one render-phase
  // side effect.
  //
  // The condition pins the move-forward case exactly: whenever the chosen
  // portfolio is in the list the memo returns it, *unless* it was archived
  // under us, so a chosen portfolio that is present, archived, and not the one
  // selected can only be that case. Both deliberate stay-put cases -- picking
  // an archived portfolio to read its history, and a remembered archived id
  // after a reload -- keep their own id as the selection, so nothing is
  // written over them.
  useEffect(() => {
    if (chosen === null || selected === null || selected.id === chosen.id) return;
    const byChoice = portfolios.find((p) => p.id === chosen.id);
    if (byChoice?.status === "archived") remember(selected.id);
  }, [chosen, selected, portfolios]);

  const select = useCallback((id: number) => {
    setChosen({ id });
    remember(id);
  }, []);

  const value = useMemo<PortfolioState>(
    () => ({
      portfolios,
      selected,
      selectedId: selected?.id ?? null,
      select,
      isPending: query.isPending,
      // A failed list is not an empty one. Consumers have to be able to tell
      // them apart, or they offer "create your first portfolio" to a user who
      // already has several.
      isError: query.isError,
    }),
    [portfolios, selected, select, query.isPending, query.isError],
  );

  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function usePortfolio(): PortfolioState {
  const value = useContext(Context);
  if (value === null) throw new Error("usePortfolio must be used inside a PortfolioProvider");
  return value;
}

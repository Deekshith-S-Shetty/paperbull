import { useMutation, useQueryClient } from "@tanstack/react-query";
import { tradingApi } from "../api/trading";
import { usePortfolio } from "../portfolio/PortfolioContext";

export function PortfolioSwitcher() {
  const { portfolios, selectedId, select, isError, isPending } = usePortfolio();
  const queryClient = useQueryClient();
  const create = useMutation({
    mutationFn: () => tradingApi.createPortfolio("Practice"),
    onSuccess: (fresh) => {
      void queryClient.invalidateQueries({ queryKey: ["portfolios"] });
      select(fresh.id);
    },
  });

  // A failed list is not an empty one. Offering to create here would hand a
  // user who already has portfolios a button that makes a real duplicate, since
  // the backend caps neither their number nor their names.
  if (isError) return null;

  // Nor is a list we have not fetched yet an empty one: rendering the create
  // button while the request is in flight flashes "Create a portfolio" at a
  // user who has several. Same conflation as the error case above, one state
  // over.
  //
  // `isPending`, not `isLoading`: offline, a first load is paused, so it is
  // pending without fetching and `isLoading` is false while data is still
  // undefined. The create button that slipped through would queue a paused
  // mutation that fires on reconnect -- the duplicate the error guard above
  // exists to prevent, by a different route.
  if (isPending) return null;

  // A picker with exactly one active option is noise, so it is hidden — but the
  // control that adds another stays at every length, because this is the whole
  // app's only call site for `createPortfolio` and hiding it would make one
  // portfolio a dead end. An archived-only list keeps the picker, since its
  // "(archived)" label is the only place the user is told that portfolio cannot
  // trade.
  const showPicker =
    portfolios.length > 1 || (portfolios.length === 1 && portfolios[0].status === "archived");

  return (
    <div className="flex items-center gap-2">
      {showPicker && (
        <>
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
        </>
      )}
      <button
        onClick={() => create.mutate()}
        disabled={create.isPending}
        className="rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100"
      >
        {portfolios.length === 0 ? "Create a portfolio" : "New"}
      </button>
      {create.error && (
        <p role="alert" className="text-sm text-rose-600">
          {create.error.message}
        </p>
      )}
    </div>
  );
}

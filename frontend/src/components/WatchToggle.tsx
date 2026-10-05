import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { tradingApi } from "../api/trading";

// Reads the same `["watchlist"]` query WatchlistPage uses, rather than a
// per-instrument "is this watched" endpoint -- so toggling from the stock
// page and removing from the watchlist screen both work off one cached list
// that can never disagree with itself, and adding here needs no extra request.
export function WatchToggle({ instrumentId, symbol }: { instrumentId: number; symbol: string }) {
  const watchlist = useQuery({ queryKey: ["watchlist"], queryFn: () => tradingApi.watchlist() });
  const queryClient = useQueryClient();

  const toggle = useMutation({
    // `watch` resolves with the new WatchlistItemOut, `unwatch` with nothing;
    // neither value is used -- the query this component reads is refetched
    // on success instead -- so this is written to return Promise<void>
    // either way rather than a union of two differently-typed promises.
    mutationFn: async (watched: boolean) => {
      if (watched) await tradingApi.unwatch(instrumentId);
      else await tradingApi.watch(instrumentId);
    },
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["watchlist"] }),
  });

  // A list not yet fetched is not an empty one -- see PortfolioSwitcher.tsx
  // for the full reasoning. An error leaves the same gap: either way we do
  // not actually know whether this instrument is watched, so the button
  // stays disabled rather than guessing "Watch" and flipping once the real
  // answer lands -- the same lie one state over.
  // The two states are distinguished only by the tooltip, not by the label or
  // the disabled state, because the user's options are identical either way.
  // A failed load says so rather than staying silently inert: a button that
  // never enables and never explains itself reads as a broken feature.
  if (watchlist.isPending || watchlist.isError) {
    return (
      <button
        disabled
        title={watchlist.isError ? "Watchlist unavailable — try again shortly" : undefined}
        className="rounded-md border border-slate-300 px-3 py-1 text-sm text-slate-400"
      >
        Watch
      </button>
    );
  }

  const watched = watchlist.data.some((w) => w.instrument_id === instrumentId);

  return (
    <div className="flex items-center gap-2">
      <button
        aria-pressed={watched}
        // The visible label stays the plain verb so the accessible name
        // matches it exactly; the symbol goes in the tooltip instead of an
        // aria-label, since an aria-label would replace "Watch" as the
        // accessible name and break a test that looks for that exact name.
        title={`${watched ? "Unwatch" : "Watch"} ${symbol}`}
        onClick={() => toggle.mutate(watched)}
        disabled={toggle.isPending}
        className={`rounded-md border px-3 py-1 text-sm ${
          watched ? "border-emerald-600 bg-emerald-50 text-emerald-700" : "border-slate-300 hover:bg-slate-100"
        }`}
      >
        {watched ? "Unwatch" : "Watch"}
      </button>
      {toggle.isError && (
        <p role="alert" className="text-rose-600">
          {toggle.error.message}
        </p>
      )}
    </div>
  );
}

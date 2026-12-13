import { apiFetch } from "./client";
import type { ArenaMode, ArenaRanking, ArenaResponse } from "./types";

export const arenaApi = {
  // `horizon` is always "all" here -- Task 9's leaderboard is one flat table
  // with a Horizon column (T8-R5/R6: rank is computed per slot, and the
  // benchmark rides along with every single-slot filter anyway), so this
  // page never needs the per-slot view the API also supports.
  get: (ranking: ArenaRanking, mode: ArenaMode) =>
    apiFetch<ArenaResponse>(`/arena?horizon=all&ranking=${ranking}&mode=${mode}`),
};

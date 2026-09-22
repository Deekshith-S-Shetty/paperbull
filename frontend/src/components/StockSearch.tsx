import { useQuery } from "@tanstack/react-query";
import { useState, type KeyboardEvent } from "react";
import { useNavigate } from "react-router";
import { marketDataApi } from "../api/marketData";
import type { Instrument } from "../api/types";
import { useDebouncedValue } from "../lib/useDebouncedValue";

export function StockSearch({ debounceMs = 250 }: { debounceMs?: number }) {
  const [text, setText] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const query = useDebouncedValue(text.trim(), debounceMs);
  const navigate = useNavigate();
  const { data = [], isFetching } = useQuery({
    queryKey: ["instrument-search", query],
    queryFn: () => marketDataApi.search(query),
    enabled: query.length > 0,
    staleTime: 60_000,
  });

  function choose(instrument: Instrument) {
    setText("");
    setOpen(false);
    navigate(`/stocks/${instrument.id}`);
  }

  function onKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActive((i) => Math.min(i + 1, Math.max(data.length - 1, 0)));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive((i) => Math.max(i - 1, 0));
    } else if (event.key === "Enter" && data[active]) {
      event.preventDefault();
      choose(data[active]);
    } else if (event.key === "Escape") {
      setOpen(false);
    }
  }

  const showList = open && query.length > 0;
  return (
    <div className="relative w-full max-w-md">
      <input
        role="combobox"
        aria-label="Search stocks"
        aria-expanded={showList}
        aria-controls="stock-search-results"
        aria-autocomplete="list"
        placeholder="Search any NSE stock…"
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          setOpen(true);
          setActive(0);
        }}
        onKeyDown={onKeyDown}
        onBlur={() => setOpen(false)}
        className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
      />
      {showList && (
        <ul
          id="stock-search-results"
          role="listbox"
          className="absolute z-20 mt-1 max-h-80 w-full overflow-auto rounded-md border border-slate-200 bg-white shadow-lg"
        >
          {data.map((instrument, index) => (
            <li
              key={instrument.id}
              role="option"
              aria-selected={index === active}
              onMouseDown={(e) => {
                e.preventDefault();
                choose(instrument);
              }}
              className={`flex cursor-pointer justify-between gap-3 px-3 py-2 text-sm ${index === active ? "bg-emerald-50" : ""}`}
            >
              <span className="font-semibold">{instrument.symbol}</span>{" "}
              <span className="truncate text-slate-500">{instrument.name}</span>
            </li>
          ))}
          {!isFetching && data.length === 0 && (
            <li role="presentation" className="px-3 py-2 text-sm text-slate-500">
              No matches
            </li>
          )}
        </ul>
      )}
    </div>
  );
}

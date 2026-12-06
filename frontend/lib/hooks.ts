"use client";

import { useCallback, useEffect, useRef, useState } from "react";

/** Fetch data and refresh it every `intervalMs` (pauses while the tab is hidden). */
export function usePoll<T>(fetcher: () => Promise<T>, intervalMs = 3000, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const fetcherRef = useRef(fetcher);
  const requestId = useRef(0);
  const inFlight = useRef(false);
  fetcherRef.current = fetcher;

  const refresh = useCallback(async () => {
    const id = ++requestId.current;
    inFlight.current = true;
    try {
      const d = await fetcherRef.current();
      if (id === requestId.current) {
        setData(d);
        setError(null);
      }
    } catch (e) {
      if (id === requestId.current) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (id === requestId.current) {
        inFlight.current = false;
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    let timer: ReturnType<typeof setInterval> | null = null;
    setLoading(true);
    setData(null); // values fetched for previous filters must not appear beneath the new selection
    setError(null);
    refresh();
    if (intervalMs > 0) {
      timer = setInterval(() => {
        if (!inFlight.current && (typeof document === "undefined" || !document.hidden)) refresh();
      }, intervalMs);
    }
    return () => {
      ++requestId.current; // invalidate work from the old filters or an unmounted component
      if (timer) clearInterval(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [intervalMs, refresh, ...deps]);

  return { data, error, loading, refresh };
}

/** Wrap an async action with busy/error state. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = useCallback(async <T,>(fn: () => Promise<T>): Promise<T | undefined> => {
    setBusy(true);
    setError(null);
    try {
      return await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return undefined;
    } finally {
      setBusy(false);
    }
  }, []);
  return { busy, error, run, setError };
}
